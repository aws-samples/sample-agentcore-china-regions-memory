import { CfnOutput, Duration, Stack, StackProps } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as apigw from 'aws-cdk-lib/aws-apigateway';
import * as logs from 'aws-cdk-lib/aws-logs';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { AppConfig, ecsImage, modelEnv, modelSecrets } from './config';
import { FoundationStack } from './foundation-stack';

export interface MemoryStackProps extends StackProps {
  config: AppConfig;
  foundation: FoundationStack;
}

/**
 * AgentCore Memory replacement: API service behind a private API Gateway (AWS_IAM) and an internal NLB, plus an
 * extraction worker, both on Fargate.
 * Agents reach it through the agentcore-cn SDK (AGENTCORE_CN_MEMORY_ENDPOINT = the MemoryEndpoint output).
 */
export class MemoryStack extends Stack {
  readonly endpoint: string;

  constructor(scope: Construct, id: string, props: MemoryStackProps) {
    super(scope, id, props);
    const { config: cfg, foundation } = props;
    const db = foundation.database!;
    const dbSecret = db.secret!;

    const image = ecsImage(this, cfg, 'memory');
    const runtimePlatform = {
      cpuArchitecture: ecs.CpuArchitecture.of(cfg.cpuArchitecture),
      operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
    };
    // Callers allowed by the API resource policy (fail closed): IAM role ARNs, wildcards allowed (ArnLike on
    // aws:PrincipalArn). Outside testMode they must be given explicitly, e.g. the Runtime execution role; testMode
    // alone falls back to every role in this account. The optional acceptance host's role is added automatically.
    const allowedPrincipals = (cfg.memoryAllowedPrincipals ?? '').split(',').map((p) => p.trim()).filter(Boolean);
    if (allowedPrincipals.length === 0) {
      if (!cfg.testMode) {
        throw new Error('set -c memoryAllowedPrincipals=arn:aws-cn:iam::<account>:role/<RuntimeRole> '
          + '(comma-separated IAM role ARNs; API Gateway denies every caller that is not listed)');
      }
      allowedPrincipals.push(`arn:${this.partition}:iam::${this.account}:role/*`);
    }
    const acceptanceRole = cfg.memoryAcceptanceHost ? new iam.Role(this, 'AcceptanceHostRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore')],
    }) : undefined;
    if (acceptanceRole) allowedPrincipals.push(acceptanceRole.roleArn);
    const environment = {
      ...modelEnv(cfg),
      MEMORY_ACCOUNT_ID: this.account,
      PORT: '8080',
      PGHOST: db.clusterEndpoint.hostname,
      PGPORT: String(db.clusterEndpoint.port),
      PGDATABASE: 'agentcore',
      // TLS to Aurora with certificate and host name verification (RDS China-region root CAs baked into the image).
      PGSSLMODE: 'verify-full',
      PGSSLROOTCERT: '/app/certs/rds-cn-global-bundle.pem',
      ...(cfg.memoryCollection ? { MEM0_COLLECTION: cfg.memoryCollection } : {}),
    };
    const secrets = {
      PGUSER: ecs.Secret.fromSecretsManager(dbSecret, 'username'),
      PGPASSWORD: ecs.Secret.fromSecretsManager(dbSecret, 'password'),
      ...modelSecrets(cfg, foundation.modelSecret, { llm: true, embedding: true }),
    };

    const sg = new ec2.SecurityGroup(this, 'TaskSg', { vpc: foundation.vpc });
    // Defined in this stack (not via addIngressRule on the foundation SG) to avoid a cross-stack cycle.
    new ec2.CfnSecurityGroupIngress(this, 'DbIngress', {
      groupId: foundation.databaseSecurityGroup.securityGroupId,
      sourceSecurityGroupId: sg.securityGroupId,
      ipProtocol: 'tcp',
      fromPort: 5432,
      toPort: 5432,
      description: 'memory tasks',
    });

    const task = (name: string, command: string[], cpu: number, memoryLimitMiB: number, port?: number) => {
      const def = new ecs.FargateTaskDefinition(this, `${name}Task`, { cpu, memoryLimitMiB, runtimePlatform });
      def.addContainer(name, {
        image,
        command,
        environment,
        secrets,
        portMappings: port ? [{ containerPort: port }] : undefined,
        logging: ecs.LogDrivers.awsLogs({
          streamPrefix: name,
          logGroup: new logs.LogGroup(this, `${name}Logs`, { retention: logs.RetentionDays.ONE_MONTH }),
        }),
      });
      NagSuppressions.addResourceSuppressions(def, [
        { id: 'AwsSolutions-ECS2', reason: 'Only non-secret settings (model names, ports, database host) are plain environment '
          + 'variables; the database password and model API keys are injected from Secrets Manager (secrets).' },
        { id: 'AwsSolutions-IAM5', reason: 'The execution role needs ecr:GetAuthorizationToken, which does not support '
          + 'resource-level permissions; image pull, log and secret access are scoped by CDK grants.' },
      ], true);
      return def;
    };

    const api = new ecs.FargateService(this, 'ApiService', {
      cluster: foundation.cluster,
      taskDefinition: task('api', ['api'], 1024, 2048, 8080),
      desiredCount: cfg.testMode ? 1 : 2,
      minHealthyPercent: 100,
      securityGroups: [sg],
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      circuitBreaker: { rollback: true },
    });
    new ecs.FargateService(this, 'WorkerService', {
      cluster: foundation.cluster,
      taskDefinition: task('worker', ['worker'], 1024, 2048),
      desiredCount: 1,
      minHealthyPercent: 0,
      securityGroups: [sg],
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      circuitBreaker: { rollback: true },
    });

    // Entry point: a private REST API with AWS_IAM authorization. API Gateway verifies the caller's SigV4 signature and
    // evaluates IAM (resource policy below + the caller's identity policy); the service has no authentication code.
    // Only API Gateway reaches the service: the NLB accepts PrivateLink traffic from the VPC link and nothing else.
    const nlbSg = new ec2.SecurityGroup(this, 'NlbSg', {
      vpc: foundation.vpc,
      allowAllOutbound: false,
      description: 'memory NLB: no inbound rules; reached only through the API Gateway VPC link (PrivateLink)',
    });
    nlbSg.addEgressRule(ec2.Peer.securityGroupId(sg.securityGroupId), ec2.Port.tcp(8080), 'to memory api tasks');
    const nlb = new elbv2.NetworkLoadBalancer(this, 'Nlb', {
      vpc: foundation.vpc,
      internetFacing: false,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [nlbSg],
      // Inbound rules (none) apply to all non-PrivateLink traffic, so other hosts in the VPC cannot bypass API Gateway.
      enforceSecurityGroupInboundRulesOnPrivateLinkTraffic: false,
    });
    nlb.addListener('Api', { port: 8080, protocol: elbv2.Protocol.TCP }).addTargets('Api', {
      port: 8080,
      targets: [api],
      healthCheck: { protocol: elbv2.Protocol.HTTP, path: '/ping', interval: Duration.seconds(15) },
      deregistrationDelay: Duration.seconds(30),
    });
    sg.addIngressRule(nlbSg, ec2.Port.tcp(8080), 'from the NLB (API Gateway VPC link)');
    NagSuppressions.addResourceSuppressions(nlb, [
      { id: 'AwsSolutions-ELB2', reason: 'NLB access logs exist only for TLS listeners; this NLB is reached only by API Gateway over the '
        + 'VPC link, and every call is logged by the service audit log (caller ARN, operation, memory id, status).' },
    ]);

    // Interface endpoint for execute-api in this VPC. Private DNS stays off so other private APIs and execute-api
    // calls in a shared VPC are unaffected; callers use the endpoint-specific host name in MemoryEndpoint.
    const vpceSg = new ec2.SecurityGroup(this, 'ApiEndpointSg', { vpc: foundation.vpc, description: 'execute-api endpoint: HTTPS from the VPC' });
    vpceSg.addIngressRule(ec2.Peer.ipv4(foundation.vpc.vpcCidrBlock), ec2.Port.tcp(443), 'in-VPC callers (HTTPS)');
    NagSuppressions.addResourceSuppressions(vpceSg, [
      { id: 'AwsSolutions-EC23', reason: 'Ingress is limited to the VPC CIDR (resolved at deploy time), not 0.0.0.0/0.' },
    ]);
    const endpoint = new ec2.InterfaceVpcEndpoint(this, 'ApiEndpoint', {
      vpc: foundation.vpc,
      service: ec2.InterfaceVpcEndpointAwsService.APIGATEWAY,
      privateDnsEnabled: false,
      subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [vpceSg],
    });

    const invoke = (effect: iam.Effect, conditions: Record<string, unknown>) => new iam.PolicyStatement({
      effect, principals: [new iam.AnyPrincipal()], actions: ['execute-api:Invoke'], resources: ['execute-api:/*'], conditions,
    });
    const restApi = new apigw.RestApi(this, 'Api', {
      restApiName: `${cfg.prefix}-memory`,
      description: 'AgentCore Memory API (China Regions), private, AWS_IAM authorization',
      endpointConfiguration: { types: [apigw.EndpointType.PRIVATE], vpcEndpoints: [endpoint] },
      policy: new iam.PolicyDocument({ statements: [
        // Fail closed: only the listed caller roles, and only through this VPC's endpoint.
        invoke(iam.Effect.ALLOW, { StringEquals: { 'aws:SourceVpce': endpoint.vpcEndpointId }, ArnLike: { 'aws:PrincipalArn': allowedPrincipals } }),
        invoke(iam.Effect.DENY, { StringNotEquals: { 'aws:SourceVpce': endpoint.vpcEndpointId } }),
        // Same-account callers are allowed when EITHER the identity policy or the resource policy allows them, so
        // the list is enforced with an explicit Deny for every principal that is not listed.
        invoke(iam.Effect.DENY, { ArnNotLike: { 'aws:PrincipalArn': allowedPrincipals } }),
      ] }),
      deployOptions: { stageName: 'prod', throttlingRateLimit: 200, throttlingBurstLimit: 400 },
      cloudWatchRole: false,
      defaultMethodOptions: { authorizationType: apigw.AuthorizationType.IAM },
    });
    const vpcLink = new apigw.VpcLink(this, 'VpcLink', { targets: [nlb] });
    const integration = new apigw.Integration({
      type: apigw.IntegrationType.HTTP_PROXY,
      integrationHttpMethod: 'ANY',
      uri: `http://${nlb.loadBalancerDnsName}:8080/{proxy}`,
      options: {
        connectionType: apigw.ConnectionType.VPC_LINK,
        vpcLink,
        requestParameters: {
          'integration.request.path.proxy': 'method.request.path.proxy',
          // The verified caller, for the service's audit log (overwrites any client-supplied value).
          'integration.request.header.X-AgentCore-CN-Caller': 'context.identity.userArn',
        },
      },
    });
    restApi.root.addResource('{proxy+}').addMethod('ANY', integration, {
      authorizationType: apigw.AuthorizationType.IAM,
      requestParameters: { 'method.request.path.proxy': true },
    });
    NagSuppressions.addResourceSuppressions(restApi, [
      { id: 'AwsSolutions-APIG1', reason: 'Stage access logging needs the account-wide API Gateway CloudWatch role, which this sample '
        + 'does not change; the service writes an audit line per call (caller ARN, operation, memory id, status).' },
      { id: 'AwsSolutions-APIG6', reason: 'Execution logging needs the account-wide API Gateway CloudWatch role (see APIG1).' },
      { id: 'AwsSolutions-APIG2', reason: 'The service validates every request against the AgentCore Memory API shapes and returns '
        + 'ValidationException, as the native API does.' },
      { id: 'AwsSolutions-APIG3', reason: 'Private API reachable only through an interface endpoint in this VPC and only by the '
        + 'listed IAM roles; AWS WAF is optional hardening.' },
      { id: 'AwsSolutions-COG4', reason: 'Callers are AWS workloads (AgentCore Runtime roles) authorized with AWS_IAM (SigV4), not Cognito users.' },
    ], true);

    // Drop CDK's default stage URL output: it is the non-endpoint host name, which a private API cannot use.
    restApi.node.tryRemoveChild('Endpoint');
    this.endpoint = `https://${restApi.restApiId}-${endpoint.vpcEndpointId}.execute-api.${this.region}.${this.urlSuffix}/prod`;
    new CfnOutput(this, 'MemoryEndpoint', {
      value: this.endpoint,
      description: 'Set as AGENTCORE_CN_MEMORY_ENDPOINT on the AgentCore Runtime (reachable only from this VPC)',
    });
    new CfnOutput(this, 'MemoryApiArn', {
      value: this.formatArn({ service: 'execute-api', resource: restApi.restApiId }),
      description: 'Memory API ARN; grant callers execute-api:Invoke on <MemoryApiArn>/prod/*/*',
    });

    if (cfg.memoryAcceptanceHost) {
      // Acceptance host: the API is private to this VPC, so the acceptance scripts must run inside the VPC. Reached only through
      // SSM Session Manager (no inbound rules, no key pair); its role is added to the API resource policy above. Remove with -c memoryAcceptanceHost=false.
      const hostSg = new ec2.SecurityGroup(this, 'AcceptanceHostSg', {
        vpc: foundation.vpc,
        allowAllOutbound: true,
        description: 'memory acceptance host: no inbound',
      });
      const role = acceptanceRole!;
      role.addToPolicy(new iam.PolicyStatement({ actions: ['execute-api:Invoke'], resources: [restApi.arnForExecuteApi('*', '/*', 'prod')] }));
      NagSuppressions.addResourceSuppressions(role, [
        { id: 'AwsSolutions-IAM4', reason: 'AmazonSSMManagedInstanceCore is the AWS-maintained minimum for Session Manager access.' },
        { id: 'AwsSolutions-IAM5', reason: 'execute-api:Invoke on every route of this one Memory API (stage/method/path wildcards), which the acceptance scripts exercise.' },
      ], true);
      foundation.modelSecret.grantRead(role);   // acceptance agent's model credentials (same secret as the service)
      const host = new ec2.Instance(this, 'AcceptanceHost', {
        vpc: foundation.vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        instanceType: new ec2.InstanceType('t4g.small'),
        machineImage: ec2.MachineImage.latestAmazonLinux2023({ cpuType: ec2.AmazonLinuxCpuType.ARM_64 }),
        securityGroup: hostSg,
        role,
        requireImdsv2: true,
        blockDevices: [{ deviceName: '/dev/xvda', volume: ec2.BlockDeviceVolume.ebs(20, { encrypted: true }) }],
      });
      NagSuppressions.addResourceSuppressions(host, [
        { id: 'AwsSolutions-EC28', reason: 'Optional, short-lived acceptance host (-c memoryAcceptanceHost=false removes it); basic monitoring is enough.' },
        { id: 'AwsSolutions-EC29', reason: 'Optional, short-lived acceptance host that is meant to be removed after acceptance; termination protection would block that.' },
      ]);
      new CfnOutput(this, 'AcceptanceHostId', {
        value: host.instanceId,
        description: 'aws ssm start-session --target <id>; see docs/deploy-en.html',
      });
    }
  }
}

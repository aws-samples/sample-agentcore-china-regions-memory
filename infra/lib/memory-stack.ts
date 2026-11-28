import { Annotations, CfnOutput, Duration, RemovalPolicy, Stack, StackProps } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as acm from 'aws-cdk-lib/aws-certificatemanager';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as route53Targets from 'aws-cdk-lib/aws-route53-targets';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { AppConfig, ecsImage, modelEnv, modelSecrets } from './config';
import { FoundationStack } from './foundation-stack';

export interface MemoryStackProps extends StackProps {
  config: AppConfig;
  foundation: FoundationStack;
}

/**
 * AgentCore Memory replacement: API service behind an internal ALB plus an extraction worker, both on Fargate.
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
    // Caller allow list (fail closed). Outside testMode it must be given explicitly, e.g. the Runtime execution role;
    // testMode alone falls back to every assumed role in this account. The optional acceptance host is added below.
    const allowedPrincipals = (cfg.memoryAllowedPrincipals ?? '').split(',').map((p) => p.trim()).filter(Boolean);
    if (allowedPrincipals.length === 0) {
      if (!cfg.testMode) {
        throw new Error('set -c memoryAllowedPrincipals=arn:aws-cn:sts::<account>:assumed-role/<RuntimeRole>/* '
          + '(comma-separated; the service denies every caller that is not listed)');
      }
      allowedPrincipals.push(`arn:${this.partition}:sts::${this.account}:assumed-role/*`);
    }
    const acceptanceRole = cfg.memoryAcceptanceHost ? new iam.Role(this, 'AcceptanceHostRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore')],
    }) : undefined;
    if (acceptanceRole) allowedPrincipals.push(`arn:${this.partition}:sts::${this.account}:assumed-role/${acceptanceRole.roleName}/*`);
    const environment = {
      ...modelEnv(cfg),
      MEMORY_ACCOUNT_ID: this.account,
      PORT: '8080',
      MEMORY_ALLOWED_PRINCIPALS: allowedPrincipals.join(','),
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

    // Internal only: AgentCore Runtime in VPC mode (or any in-VPC caller) reaches it privately.
    const albSg = new ec2.SecurityGroup(this, 'AlbSg', { vpc: foundation.vpc });
    // HTTPS when a certificate is given (recommended); otherwise plain HTTP inside the VPC (non-production default).
    const https = Boolean(cfg.memoryCertificateArn);
    if (https !== Boolean(cfg.memoryDomainName)) {
      throw new Error('memoryCertificateArn and memoryDomainName must be set together (HTTPS listener)');
    }
    if (!https && !cfg.allowPlainHttp && !cfg.testMode) {
      throw new Error('set -c memoryCertificateArn=... -c memoryDomainName=... for HTTPS, or -c allowPlainHttp=true '
        + 'to accept plain HTTP inside the VPC (evaluation only)');
    }
    albSg.addIngressRule(ec2.Peer.ipv4(foundation.vpc.vpcCidrBlock), ec2.Port.tcp(https ? 443 : 80), 'in-VPC callers');
    const alb = new elbv2.ApplicationLoadBalancer(this, 'Alb', {
      vpc: foundation.vpc,
      internetFacing: false,
      securityGroup: albSg,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    });
    // ALB access logs (cdk_nag AwsSolutions-ELB2). ALB log delivery requires SSE-S3 on the bucket.
    const albLogs = new s3.Bucket(this, 'AlbLogs', {
      enforceSSL: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      lifecycleRules: [{ expiration: Duration.days(90) }],
      // Always retained: the ALB delivers logs up to ~5 minutes late, so emptying the bucket on stack deletion races
      // with late deliveries and the delete fails. Remove it by hand after the stack (docs/deploy.html#cleanup).
      removalPolicy: RemovalPolicy.RETAIN,
    });
    NagSuppressions.addResourceSuppressions(albLogs, [
      { id: 'AwsSolutions-S1', reason: 'This bucket only receives ALB access logs; logging it again would add a second log bucket with no new information.' },
    ]);
    alb.logAccessLogs(albLogs, 'memory-alb');
    NagSuppressions.addResourceSuppressions(albSg, [
      { id: 'AwsSolutions-EC23', reason: 'Ingress is limited to the VPC CIDR (resolved at deploy time), not 0.0.0.0/0.' },
    ]);
    // open: false keeps CDK from adding a 0.0.0.0/0 ingress rule; only the VPC CIDR rule above applies.
    let listener: elbv2.ApplicationListener;
    if (https) {
      // TLS terminates at the ALB (TLS 1.2+ policy); the ALB-to-task hop stays inside the task security group.
      listener = alb.addListener('Https', {
        port: 443,
        open: false,
        certificates: [acm.Certificate.fromCertificateArn(this, 'Certificate', cfg.memoryCertificateArn!)],
        sslPolicy: elbv2.SslPolicy.RECOMMENDED_TLS,
      });
      // Private hosted zone so in-VPC callers resolve the certificate's name to the internal ALB.
      const zone = new route53.PrivateHostedZone(this, 'Zone', { zoneName: cfg.memoryDomainName!, vpc: foundation.vpc });
      new route53.ARecord(this, 'Alias', { zone, target: route53.RecordTarget.fromAlias(new route53Targets.LoadBalancerTarget(alb)) });
    } else {
      // NON-PRODUCTION DEFAULT: plain HTTP inside the VPC. Memory content and the presigned STS identity header are not
      // encrypted in transit. For production deploy with -c memoryCertificateArn=... -c memoryDomainName=...
      // (docs/deploy.html).
      listener = alb.addListener('Http', { port: 80, open: false });
      Annotations.of(listener).addWarningV2('agentcore-cn:alb-http',
        'Memory ALB listens on plain HTTP inside the VPC (evaluation only, allowPlainHttp or testMode). Pass -c memoryCertificateArn=... -c memoryDomainName=... for HTTPS.');
    }
    listener.addTargets('Api', {
      port: 8080,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targets: [api],
      healthCheck: { path: '/ping', interval: Duration.seconds(15) },
      deregistrationDelay: Duration.seconds(30),
    });
    sg.addIngressRule(albSg, ec2.Port.tcp(8080), 'from ALB');

    this.endpoint = https ? `https://${cfg.memoryDomainName}` : `http://${alb.loadBalancerDnsName}`;
    new CfnOutput(this, 'MemoryEndpoint', {
      value: this.endpoint,
      description: 'Set as AGENTCORE_CN_MEMORY_ENDPOINT on the AgentCore Runtime',
    });

    if (cfg.memoryAcceptanceHost) {
      // Acceptance host: the ALB is internal, so the acceptance scripts must run inside the VPC. Reached only through
      // SSM Session Manager (no inbound rules, no key pair); its role is added to MEMORY_ALLOWED_PRINCIPALS above. Remove with -c memoryAcceptanceHost=false.
      const hostSg = new ec2.SecurityGroup(this, 'AcceptanceHostSg', {
        vpc: foundation.vpc,
        allowAllOutbound: true,
        description: 'memory acceptance host: no inbound',
      });
      const role = acceptanceRole!;
      NagSuppressions.addResourceSuppressions(role, [
        { id: 'AwsSolutions-IAM4', reason: 'AmazonSSMManagedInstanceCore is the AWS-maintained minimum for Session Manager access.' },
      ]);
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
        description: 'aws ssm start-session --target <id>; see docs/deploy.html',
      });
    }
  }
}

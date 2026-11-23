import { CfnOutput, Duration, Stack, StackProps } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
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
    const environment = {
      ...modelEnv(cfg),
      MEMORY_ACCOUNT_ID: this.account,
      PORT: '8080',
      MEMORY_ALLOWED_PRINCIPALS: cfg.memoryAllowedPrincipals ?? `arn:${this.partition}:sts::${this.account}:assumed-role/*`,
      PGHOST: db.clusterEndpoint.hostname,
      PGPORT: String(db.clusterEndpoint.port),
      PGDATABASE: 'agentcore',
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
    albSg.addIngressRule(ec2.Peer.ipv4(foundation.vpc.vpcCidrBlock), ec2.Port.tcp(80), 'in-VPC callers');
    const alb = new elbv2.ApplicationLoadBalancer(this, 'Alb', {
      vpc: foundation.vpc,
      internetFacing: false,
      securityGroup: albSg,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    });
    // open: false keeps CDK from adding a 0.0.0.0/0 ingress rule; only the VPC CIDR rule above applies.
    alb.addListener('Http', { port: 80, open: false }).addTargets('Api', {
      port: 8080,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targets: [api],
      healthCheck: { path: '/ping', interval: Duration.seconds(15) },
      deregistrationDelay: Duration.seconds(30),
    });
    sg.addIngressRule(albSg, ec2.Port.tcp(8080), 'from ALB');

    this.endpoint = `http://${alb.loadBalancerDnsName}`;
    new CfnOutput(this, 'MemoryEndpoint', {
      value: this.endpoint,
      description: 'Set as AGENTCORE_CN_MEMORY_ENDPOINT on the AgentCore Runtime',
    });

    if (cfg.memoryAcceptanceHost) {
      // Acceptance host: the ALB is internal, so the acceptance scripts must run inside the VPC. Reached only through
      // SSM Session Manager (no inbound rules, no key pair); its role is an assumed-role in this account, which the
      // service's default MEMORY_ALLOWED_PRINCIPALS accepts. Remove with -c memoryAcceptanceHost=false.
      const hostSg = new ec2.SecurityGroup(this, 'AcceptanceHostSg', {
        vpc: foundation.vpc,
        allowAllOutbound: true,
        description: 'memory acceptance host: no inbound',
      });
      const role = new iam.Role(this, 'AcceptanceHostRole', {
        assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
        managedPolicies: [iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore')],
      });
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
      new CfnOutput(this, 'AcceptanceHostId', {
        value: host.instanceId,
        description: 'aws ssm start-session --target <id>; see docs/deploy.html',
      });
    }
  }
}

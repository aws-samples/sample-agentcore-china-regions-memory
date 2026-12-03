import { Duration, RemovalPolicy, Stack, StackProps } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { AppConfig } from './config';

export interface FoundationStackProps extends StackProps {
  config: AppConfig;
}

/**
 * Shared resources: VPC, ECS cluster, Aurora PostgreSQL (pgvector) and the model-credentials secret.
 */
export class FoundationStack extends Stack {
  readonly vpc: ec2.IVpc;
  readonly cluster: ecs.Cluster;
  readonly database?: rds.DatabaseCluster;
  readonly databaseSecurityGroup: ec2.SecurityGroup;
  readonly modelSecret: secretsmanager.ISecret;

  constructor(scope: Construct, id: string, props: FoundationStackProps) {
    super(scope, id, props);
    const cfg = props.config;

    this.vpc = cfg.vpcId
      ? ec2.Vpc.fromLookup(this, 'Vpc', { vpcId: cfg.vpcId })
      : new ec2.Vpc(this, 'Vpc', { maxAzs: 2, natGateways: cfg.natGateways });
    if (!cfg.vpcId) {
      // VPC flow logs to CloudWatch Logs (cdk_nag AwsSolutions-VPC7). An existing VPC (-c vpcId) keeps its own setup.
      (this.vpc as ec2.Vpc).addFlowLog('FlowLog', {
        destination: ec2.FlowLogDestination.toCloudWatchLogs(new logs.LogGroup(this, 'FlowLogs', {
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: cfg.testMode ? RemovalPolicy.DESTROY : RemovalPolicy.RETAIN,
        })),
        trafficType: ec2.FlowLogTrafficType.ALL,
      });
    }

    this.cluster = new ecs.Cluster(this, 'Cluster', {
      vpc: this.vpc,
      clusterName: cfg.prefix,
      containerInsightsV2: ecs.ContainerInsights.ENABLED,
    });

    // Model endpoint credentials are created out of band (aws secretsmanager create-secret, see docs/deploy-en.html) so keys never enter CFN.
    this.modelSecret = secretsmanager.Secret.fromSecretNameV2(this, 'ModelSecret', cfg.modelSecretName);

    this.databaseSecurityGroup = new ec2.SecurityGroup(this, 'DbSg', { vpc: this.vpc, allowAllOutbound: false });

    if (cfg.enableMemory) {
      // Aurora PostgreSQL 17 Serverless v2 (verified orderable in cn-north-1 / cn-northwest-1); pgvector is bundled.
      this.database = new rds.DatabaseCluster(this, 'Database', {
        engine: rds.DatabaseClusterEngine.auroraPostgres({ version: rds.AuroraPostgresEngineVersion.VER_17_7 }),
        vpc: this.vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [this.databaseSecurityGroup],
        writer: rds.ClusterInstance.serverlessV2('writer'),
        readers: cfg.testMode ? [] : [rds.ClusterInstance.serverlessV2('reader', { scaleWithWriter: true })],
        serverlessV2MinCapacity: 0.5,
        serverlessV2MaxCapacity: 8,
        defaultDatabaseName: 'agentcore',
        credentials: rds.Credentials.fromGeneratedSecret('agentcore'),
        storageEncrypted: true,
        iamAuthentication: true,   // cdk_nag AwsSolutions-RDS6; the service itself uses the generated secret
        backup: { retention: Duration.days(7) },
        deletionProtection: !cfg.testMode,
        removalPolicy: cfg.testMode ? RemovalPolicy.DESTROY : RemovalPolicy.SNAPSHOT,
      });
      // applyToChildren: the generated secret is a child of the cluster (Database/Secret).
      NagSuppressions.addResourceSuppressions(this.database, [{
        id: 'AwsSolutions-SMG4',
        reason: 'Rotating the database password breaks the long-lived connection pools of the Memory tasks until they '
          + 'restart. Enable rotation (single-user, Secrets Manager rotation Lambda) together with a rolling restart '
          + 'of the ECS services if your policy requires it.',
      }], true);
      if (cfg.testMode) {
        NagSuppressions.addResourceSuppressions(this.database, [{
          id: 'AwsSolutions-RDS10',
          reason: 'testMode only: disposable test deployments turn deletion protection off so the stack can be destroyed. '
            + 'Default deployments keep it on.',
        }]);
      }
    }
  }
}

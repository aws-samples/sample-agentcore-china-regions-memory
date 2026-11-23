import { Duration, RemovalPolicy, Stack, StackProps } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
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

    this.cluster = new ecs.Cluster(this, 'Cluster', {
      vpc: this.vpc,
      clusterName: cfg.prefix,
      containerInsightsV2: ecs.ContainerInsights.ENABLED,
    });

    // Model endpoint credentials are created out of band (aws secretsmanager create-secret, see docs/deploy.html) so keys never enter CFN.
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
        backup: { retention: Duration.days(7) },
        deletionProtection: !cfg.testMode,
        removalPolicy: cfg.testMode ? RemovalPolicy.DESTROY : RemovalPolicy.SNAPSHOT,
      });
    }
  }
}

import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps } from 'aws-cdk-lib';
import * as codebuild from 'aws-cdk-lib/aws-codebuild';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { AppConfig, IMAGES } from './config';

export interface BuildStackProps extends StackProps {
  config: AppConfig;
}

/**
 * Builds component images inside the China region (no local Docker needed): scripts/build-images.sh uploads the
 * repo to the source bucket and starts the CodeBuild projects, which push to the ECR repositories below. Other stacks
 * then reference the images with `-c imageTag=<tag>`.
 */
export class BuildStack extends Stack {
  constructor(scope: Construct, id: string, props: BuildStackProps) {
    super(scope, id, props);
    const cfg = props.config;
    const destroy = cfg.testMode ? RemovalPolicy.DESTROY : RemovalPolicy.RETAIN;

    // Server access logs of the source bucket (cdk_nag AwsSolutions-S1).
    const accessLogs = new s3.Bucket(this, 'AccessLogs', {
      enforceSSL: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_PREFERRED,
      lifecycleRules: [{ expiration: Duration.days(90) }],
      // Always retained: S3 delivers access logs with a delay, so emptying the bucket on stack deletion races with
      // late deliveries and the delete fails. Remove it by hand after the stack (docs/deploy-en.html#cleanup).
      removalPolicy: RemovalPolicy.RETAIN,
    });
    NagSuppressions.addResourceSuppressions(accessLogs, [
      { id: 'AwsSolutions-S1', reason: 'This bucket is the access-log destination; logging it to itself would loop.' },
    ]);
    const source = new s3.Bucket(this, 'Source', {
      serverAccessLogsBucket: accessLogs,
      serverAccessLogsPrefix: 'source/',
      enforceSSL: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      lifecycleRules: [{ expiration: Duration.days(7) }],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    const repos = Object.values(IMAGES).map((img) => new ecr.Repository(this, `Repo-${img.repo}`, {
      repositoryName: `${cfg.prefix}/${img.repo}`,
      imageScanOnPush: true,
      // Lambda functions pin image digests: expiring an in-use image breaks later updates *and* rollbacks
      // ("Image ID cannot be found"), so only expire untagged images and keep a generous history.
      lifecycleRules: [
        { tagStatus: ecr.TagStatus.UNTAGGED, maxImageAge: Duration.days(7) },
        { tagStatus: ecr.TagStatus.ANY, maxImageCount: 100 },
      ],
      removalPolicy: destroy,
      emptyOnDelete: cfg.testMode,
    }));

    // Customer managed key for CodeBuild build artifacts and logs (cdk_nag AwsSolutions-CB4).
    const buildKey = new kms.Key(this, 'BuildKey', {
      description: `${cfg.prefix} CodeBuild encryption`,
      enableKeyRotation: true,
      pendingWindow: Duration.days(7),
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const project = (name: string, arm: boolean) => {
      const p = new codebuild.Project(this, name, {
        projectName: `${cfg.prefix}-${name.toLowerCase()}`,
        encryptionKey: buildKey,
        source: codebuild.Source.s3({ bucket: source, path: 'source.zip' }),
        environment: {
          buildImage: arm
            ? codebuild.LinuxArmBuildImage.fromCodeBuildImageId('aws/codebuild/amazonlinux-aarch64-standard:3.0')
            : codebuild.LinuxBuildImage.fromCodeBuildImageId('aws/codebuild/amazonlinux-x86_64-standard:5.0'),
          computeType: arm ? codebuild.ComputeType.LARGE : codebuild.ComputeType.MEDIUM,
          privileged: true,
        },
        timeout: Duration.minutes(60),
        // Which images to build and with which tag are passed per build by scripts/build-images.sh.
        buildSpec: codebuild.BuildSpec.fromObject({
          version: '0.2',
          env: { shell: 'bash' },
          phases: {
            pre_build: {
              commands: [
                'REGISTRY=${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com.cn',
                'aws ecr get-login-password | docker login --username AWS --password-stdin $REGISTRY',
              ],
            },
            build: {
              commands: [
                // IMAGE_SPECS: "repo|dockerfile|context ..." ; build args shared by all images.
                'for spec in $IMAGE_SPECS; do IFS="|" read -r repo file ctx <<< "$spec"; '
                + 'echo "== $repo"; '
                + 'docker build -f "$file" ${BASE_IMAGE:+--build-arg BASE_IMAGE=$BASE_IMAGE} '
                + '--build-arg PIP_INDEX_URL=$PIP_INDEX_URL -t "$REGISTRY/$PREFIX/$repo:$IMAGE_TAG" "$ctx" '
                + '&& docker push "$REGISTRY/$PREFIX/$repo:$IMAGE_TAG" || exit 1; done',
              ],
            },
          },
        }),
        environmentVariables: {
          AWS_ACCOUNT_ID: { value: this.account },
          PREFIX: { value: cfg.prefix },
          PIP_INDEX_URL: { value: cfg.pipIndexUrl ?? 'https://mirrors.aliyun.com/pypi/simple/' },
        },
      });
      source.grantRead(p);
      repos.forEach((r) => r.grantPullPush(p));
      NagSuppressions.addResourceSuppressions(p, [{
        id: 'AwsSolutions-IAM5',
        reason: 'Generated by CDK grants: read of objects in the source bucket (bucket/*), the project\'s own log group '
          + 'and report groups (name-*), and ecr:GetAuthorizationToken, which does not support resource-level permissions. '
          + 'ECR push/pull is scoped to the repositories of this stack.',
      }], true);
      return p;
    };

    const x86 = project('ImagesX86', false);
    const arm = project('ImagesArm', true);

    new CfnOutput(this, 'SourceBucket', { value: source.bucketName });
    new CfnOutput(this, 'X86Project', { value: x86.projectName });
    new CfnOutput(this, 'ArmProject', { value: arm.projectName });
  }
}

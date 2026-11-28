import * as path from 'path';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct, Node } from 'constructs';

/** Repo root, used to locate component Docker build contexts. */
export const REPO_ROOT = path.resolve(__dirname, '..', '..');
export const componentPath = (...p: string[]) => path.join(REPO_ROOT, 'components', ...p);

/** Container images: ECR repo name (under `<prefix>/`), Dockerfile and build context relative to the repo root. */
export const IMAGES = {
  memory: { repo: 'memory', file: 'components/memory/Dockerfile', context: 'components/memory' },
  memoryCsAgent: { repo: 'memory-cs-agent', file: 'examples/memory-cs-agent/Dockerfile', context: '.' },
} as const;
export type ImageKey = keyof typeof IMAGES;

export interface AppConfig {
  prefix: string;
  /** Test deployments: no deletion protection, resources destroyed with the stack, smallest sizes. */
  testMode: boolean;
  /** When set, use images pushed by the build stack (scripts/build-images.sh) instead of building locally. */
  imageTag?: string;
  embeddingProvider: string;
  vpcId?: string;
  natGateways: number;
  cpuArchitecture: 'X86_64' | 'ARM64';
  /** Optional base image overrides, e.g. a mirror in China ECR. */
  baseImagePython?: string;
  baseImageLambdaPython?: string;
  pipIndexUrl?: string;
  /** Secrets Manager secret holding {"LLM_API_KEY": "...", "EMBEDDING_API_KEY": "..."}. */
  modelSecretName: string;
  llmProvider: string;
  llmBaseUrl?: string;
  llmModel?: string;
  embeddingBaseUrl?: string;
  embeddingModel?: string;
  embeddingDims: number;
  memoryAllowedPrincipals?: string;
  /** ACM certificate ARN (imported, or issued by AWS Private CA) for an HTTPS listener on the Memory ALB. */
  memoryCertificateArn?: string;
  /** Domain name in that certificate; the stack creates a private hosted zone record pointing it at the ALB. */
  memoryDomainName?: string;
  /** Explicit opt-in to a plain-HTTP listener (evaluation only) when no certificate is given. */
  allowPlainHttp: boolean;
  /** Optional in-VPC host (SSM Session Manager only, no inbound ports) for running the Memory acceptance scripts. */
  memoryAcceptanceHost: boolean;
  /** mem0 collection (pgvector table) for long-term records; change it together with the embedding model / dims. */
  memoryCollection?: string;
  enableMemory: boolean;
}

function ctx(node: Node, key: string): any {
  const v = node.tryGetContext(key);
  return v === '' ? undefined : v;
}

const bool = (v: unknown, dflt: boolean) => (v === undefined ? dflt : v === true || v === 'true');

export function loadConfig(node: Node): AppConfig {
  // Only OpenAI-compatible model endpoints: global-region Bedrock would need long-term access keys in China.
  for (const key of ['llmProvider', 'embeddingProvider']) {
    const v = ctx(node, key);
    if (v !== undefined && v !== 'openai') throw new Error(`-c ${key}=${v} is not supported; use openai (an OpenAI-compatible endpoint)`);
  }
  return {
    prefix: ctx(node, 'prefix') ?? 'agentcore-cn',
    testMode: bool(ctx(node, 'testMode'), false),
    imageTag: ctx(node, 'imageTag'),
    embeddingProvider: ctx(node, 'embeddingProvider') ?? ctx(node, 'llmProvider') ?? 'openai',
    vpcId: ctx(node, 'vpcId'),
    natGateways: Number(ctx(node, 'natGateways') ?? 1),
    cpuArchitecture: ctx(node, 'cpuArchitecture') ?? 'X86_64',
    baseImagePython: ctx(node, 'baseImagePython'),
    baseImageLambdaPython: ctx(node, 'baseImageLambdaPython'),
    pipIndexUrl: ctx(node, 'pipIndexUrl'),
    modelSecretName: ctx(node, 'modelSecretName') ?? 'agentcore-cn/model',
    llmProvider: ctx(node, 'llmProvider') ?? 'openai',
    llmBaseUrl: ctx(node, 'llmBaseUrl'),
    llmModel: ctx(node, 'llmModel'),
    embeddingBaseUrl: ctx(node, 'embeddingBaseUrl'),
    embeddingModel: ctx(node, 'embeddingModel'),
    embeddingDims: Number(ctx(node, 'embeddingDims') ?? 1024),
    memoryAllowedPrincipals: ctx(node, 'memoryAllowedPrincipals'),
    memoryCertificateArn: ctx(node, 'memoryCertificateArn'),
    memoryDomainName: ctx(node, 'memoryDomainName'),
    allowPlainHttp: bool(ctx(node, 'allowPlainHttp'), false),
    memoryAcceptanceHost: bool(ctx(node, 'memoryAcceptanceHost'), false),
    memoryCollection: ctx(node, 'memoryCollection'),
    enableMemory: bool(ctx(node, 'enableMemory'), true),
  };
}

/** Build args shared by all component Dockerfiles. */
export function buildArgs(cfg: AppConfig, kind: 'python' | 'lambda'): Record<string, string> {
  const args: Record<string, string> = {};
  const base = kind === 'python' ? cfg.baseImagePython : cfg.baseImageLambdaPython;
  if (base) args.BASE_IMAGE = base;
  if (cfg.pipIndexUrl) args.PIP_INDEX_URL = cfg.pipIndexUrl;
  return args;
}

/** Non-secret model endpoint env vars. */
export function modelEnv(cfg: AppConfig): Record<string, string> {
  const env: Record<string, string> = {
    LLM_PROVIDER: cfg.llmProvider,
    EMBEDDING_PROVIDER: cfg.embeddingProvider,
    EMBEDDING_DIMS: String(cfg.embeddingDims),
  };
  if (cfg.llmBaseUrl) env.LLM_BASE_URL = cfg.llmBaseUrl;
  if (cfg.llmModel) env.LLM_MODEL = cfg.llmModel;
  if (cfg.embeddingBaseUrl) env.EMBEDDING_BASE_URL = cfg.embeddingBaseUrl;
  if (cfg.embeddingModel) env.EMBEDDING_MODEL = cfg.embeddingModel;
  return env;
}

/**
 * ECS secrets from the model secret (JSON keys LLM_API_KEY / EMBEDDING_API_KEY). Only the keys a service needs are
 * referenced, because ECS fails to start a task whose secret JSON lacks a referenced key.
 */
export function modelSecrets(_cfg: AppConfig, secret: secretsmanager.ISecret, need: { llm?: boolean; embedding?: boolean })
  : Record<string, ecs.Secret> {
  const out: Record<string, ecs.Secret> = {};
  if (need.llm) out.LLM_API_KEY = ecs.Secret.fromSecretsManager(secret, 'LLM_API_KEY');
  if (need.embedding) out.EMBEDDING_API_KEY = ecs.Secret.fromSecretsManager(secret, 'EMBEDDING_API_KEY');
  return out;
}

function repoFor(scope: Construct, cfg: AppConfig, key: ImageKey): ecr.IRepository {
  const id = `Repo-${key}`;
  return (scope.node.tryFindChild(id) as ecr.IRepository | undefined)
    ?? ecr.Repository.fromRepositoryName(scope, id, `${cfg.prefix}/${IMAGES[key].repo}`);
}

/** ECS image: prebuilt from ECR when imageTag is set, otherwise built locally from the component Dockerfile. */
export function ecsImage(scope: Construct, cfg: AppConfig, key: ImageKey): ecs.ContainerImage {
  const img = IMAGES[key];
  return cfg.imageTag
    ? ecs.ContainerImage.fromEcrRepository(repoFor(scope, cfg, key), cfg.imageTag)
    : ecs.ContainerImage.fromAsset(path.join(REPO_ROOT, img.context), {  // nosemgrep
      file: path.relative(img.context, img.file),
      buildArgs: buildArgs(cfg, 'python'),
    });
}

/** Lambda container image code, same prebuilt / local rule as ecsImage. */
export function lambdaImage(scope: Construct, cfg: AppConfig, key: ImageKey, cmd?: string[]): lambda.DockerImageCode {
  const img = IMAGES[key];
  return cfg.imageTag
    ? lambda.DockerImageCode.fromEcr(repoFor(scope, cfg, key), { tagOrDigest: cfg.imageTag, cmd })
    : lambda.DockerImageCode.fromImageAsset(path.join(REPO_ROOT, img.context), {  // nosemgrep
      file: path.relative(img.context, img.file),
      buildArgs: buildArgs(cfg, 'lambda'),
      cmd,
    });
}

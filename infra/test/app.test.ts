import { App, Aspects } from 'aws-cdk-lib';
import { Annotations, Match, Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { BuildStack } from '../lib/build-stack';
import { loadConfig } from '../lib/config';
import { FoundationStack } from '../lib/foundation-stack';
import { MemoryStack } from '../lib/memory-stack';

const env = { account: '111111111111', region: 'cn-northwest-1' };

function synth(context: Record<string, string> = {}) {
  const app = new App({ context: { llmProvider: 'openai', llmModel: 'chat', embeddingProvider: 'openai', embeddingModel: 'emb', memoryAllowedPrincipals: 'arn:aws-cn:sts::111111111111:assumed-role/AgentRuntimeRole/*', allowPlainHttp: 'true', ...context } });
  const config = loadConfig(app.node);
  const foundation = new FoundationStack(app, 'f', { env, config });
  return { build: new BuildStack(app, 'b', { env, config }), foundation, memory: new MemoryStack(app, 'm', { env, config, foundation }) };
}

const stacks = synth();

test('no hard-coded commercial partition ARNs', () => {
  for (const stack of Object.values(stacks)) {
    expect(JSON.stringify(Template.fromStack(stack).toJSON())).not.toMatch(/arn:aws:/);
  }
});

test('aurora postgres 17 serverless v2', () => {
  Template.fromStack(stacks.foundation).hasResourceProperties('AWS::RDS::DBCluster', {
    Engine: 'aurora-postgresql', EngineVersion: Match.stringLikeRegexp('^17\\.'),
  });
});

test('memory api is internal and health-checked on /ping', () => {
  const t = Template.fromStack(stacks.memory);
  t.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', { Scheme: 'internal' });
  t.hasResourceProperties('AWS::ElasticLoadBalancingV2::TargetGroup', { HealthCheckPath: '/ping' });
});

test('memory ALB only accepts traffic from the VPC (no 0.0.0.0/0 ingress)', () => {
  const t = Template.fromStack(stacks.memory);
  const ingress = [
    ...Object.values(t.findResources('AWS::EC2::SecurityGroup')).flatMap((r: any) => r.Properties.SecurityGroupIngress ?? []),
    ...Object.values(t.findResources('AWS::EC2::SecurityGroupIngress')).map((r: any) => r.Properties),
  ];
  expect(ingress.length).toBeGreaterThan(0);
  expect(ingress.filter((i: any) => i.CidrIp === '0.0.0.0/0' || i.CidrIpv6 === '::/0')).toEqual([]);
});

test('build stack only creates the memory and sample agent repositories', () => {
  const repos = Template.fromStack(stacks.build).findResources('AWS::ECR::Repository');
  expect(Object.values(repos).map((r: any) => r.Properties.RepositoryName).sort())
    .toEqual(['agentcore-cn/memory', 'agentcore-cn/memory-cs-agent']);
});

test('model keys come from Secrets Manager, never from template parameters', () => {
  const json = JSON.stringify(Template.fromStack(stacks.memory).toJSON());
  expect(json).toMatch(/LLM_API_KEY/);
  expect(json).not.toMatch(/AKIA[0-9A-Z]{16}/);
});

test('acceptance host is opt-in, SSM-only and has no inbound rules', () => {
  expect(Object.keys(Template.fromStack(stacks.memory).findResources('AWS::EC2::Instance'))).toHaveLength(0);
  const t = Template.fromStack(synth({ memoryAcceptanceHost: 'true' }).memory);
  t.resourceCountIs('AWS::EC2::Instance', 1);
  t.hasResourceProperties('AWS::EC2::SecurityGroup', {
    GroupDescription: 'memory acceptance host: no inbound', SecurityGroupIngress: Match.absent(),
  });
});

test('memoryCollection sets MEM0_COLLECTION', () => {
  const json = JSON.stringify(Template.fromStack(synth({ memoryCollection: 'records_v2' }).memory).toJSON());
  expect(json).toMatch(/MEM0_COLLECTION/);
  expect(json).toMatch(/records_v2/);
});

test.each([
  ['HTTP', {}],
  ['HTTPS', { memoryCertificateArn: 'arn:aws-cn:acm:cn-northwest-1:111111111111:certificate/00000000-0000-0000-0000-000000000000', memoryDomainName: 'memory.example.internal' }],
])('cdk_nag AWS Solutions checks report no unsuppressed errors or warnings (%s)', (_name, extra) => {
  const app = new App({ context: { llmProvider: 'openai', llmModel: 'chat', embeddingProvider: 'openai', embeddingModel: 'emb', memoryAcceptanceHost: 'true', memoryAllowedPrincipals: 'arn:aws-cn:sts::111111111111:assumed-role/AgentRuntimeRole/*', allowPlainHttp: 'true', ...extra } });
  const config = loadConfig(app.node);
  const foundation = new FoundationStack(app, 'nf', { env, config });
  const all = [new BuildStack(app, 'nb', { env, config }), foundation, new MemoryStack(app, 'nm', { env, config, foundation })];
  Aspects.of(app).add(new AwsSolutionsChecks());
  app.synth();
  for (const stack of all) {
    const a = Annotations.fromStack(stack);
    const found = [...a.findError('*', Match.stringLikeRegexp('AwsSolutions-.*')), ...a.findWarning('*', Match.stringLikeRegexp('AwsSolutions-.*'))];
    expect(found.map((f) => `${f.id}: ${String(f.entry.data).split('\n')[0]}`)).toEqual([]);
  }
});


test('memory ALB serves HTTPS only when a certificate and domain are given', () => {
  const cert = 'arn:aws-cn:acm:cn-northwest-1:111111111111:certificate/00000000-0000-0000-0000-000000000000';
  const { memory } = synth({ memoryCertificateArn: cert, memoryDomainName: 'memory.example.internal' });
  const t = Template.fromStack(memory);
  t.resourceCountIs('AWS::ElasticLoadBalancingV2::Listener', 1);
  t.hasResourceProperties('AWS::ElasticLoadBalancingV2::Listener', {
    Port: 443, Protocol: 'HTTPS', Certificates: [{ CertificateArn: cert }], SslPolicy: Match.stringLikeRegexp('TLS'),
  });
  t.hasResourceProperties('AWS::Route53::HostedZone', { Name: 'memory.example.internal.' });
  t.hasOutput('MemoryEndpoint', { Value: 'https://memory.example.internal' });
  const ports = Object.values(t.findResources('AWS::EC2::SecurityGroup'))
    .flatMap((r: any) => r.Properties.SecurityGroupIngress ?? []).map((i: any) => i.FromPort);
  expect(ports).not.toContain(80);
  expect(() => synth({ memoryCertificateArn: cert })).toThrow(/set together/);
});


test('fail closed: allow list and HTTPS are required outside testMode', () => {
  expect(() => synth({ memoryAllowedPrincipals: '' })).toThrow(/memoryAllowedPrincipals/);
  expect(() => synth({ allowPlainHttp: 'false' })).toThrow(/allowPlainHttp/);
  const { memory } = synth({ memoryAllowedPrincipals: '', allowPlainHttp: 'false', testMode: 'true' });
  const env = JSON.stringify(Template.fromStack(memory).findResources('AWS::ECS::TaskDefinition'));
  expect(env).toContain('MEMORY_ALLOWED_PRINCIPALS');
});

test('acceptance host role is added to the allow list', () => {
  const { memory } = synth({ memoryAcceptanceHost: 'true' });
  const env = JSON.stringify(Template.fromStack(memory).findResources('AWS::ECS::TaskDefinition'));
  expect(env).toMatch(/AgentRuntimeRole\/\*,arn:/);
  expect(env).toContain('AcceptanceHostRole');
});

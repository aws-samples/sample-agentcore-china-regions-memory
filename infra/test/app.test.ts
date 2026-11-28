import { App, Aspects } from 'aws-cdk-lib';
import { Annotations, Match, Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { BuildStack } from '../lib/build-stack';
import { loadConfig } from '../lib/config';
import { FoundationStack } from '../lib/foundation-stack';
import { MemoryStack } from '../lib/memory-stack';

const env = { account: '111111111111', region: 'cn-northwest-1' };

function synth(context: Record<string, string> = {}) {
  const app = new App({ context: { llmProvider: 'openai', llmModel: 'chat', embeddingProvider: 'openai', embeddingModel: 'emb', memoryAllowedPrincipals: 'arn:aws-cn:iam::111111111111:role/AgentRuntimeRole', ...context } });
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

test('no security group allows 0.0.0.0/0 ingress', () => {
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
  ['default', {}],
  ['acceptance host', { memoryAcceptanceHost: 'true' }],
])('cdk_nag AWS Solutions checks report no unsuppressed errors or warnings (%s)', (_name, extra) => {
  const app = new App({ context: { llmProvider: 'openai', llmModel: 'chat', embeddingProvider: 'openai', embeddingModel: 'emb', memoryAcceptanceHost: 'true', memoryAllowedPrincipals: 'arn:aws-cn:iam::111111111111:role/AgentRuntimeRole', ...extra } });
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

test('memory API is private, IAM-authorized and reachable only through this VPC endpoint', () => {
  const t = Template.fromStack(synth().memory);
  t.hasResourceProperties('AWS::ApiGateway::RestApi', { EndpointConfiguration: { Types: ['PRIVATE'] } });
  t.hasResourceProperties('AWS::ApiGateway::Method', { HttpMethod: 'ANY', AuthorizationType: 'AWS_IAM' });
  const api = JSON.stringify(t.findResources('AWS::ApiGateway::RestApi'));
  expect(api).toContain('aws:SourceVpce');
  expect(api).toContain('AgentRuntimeRole');
  // Explicit Deny for unlisted principals: same-account identity policies alone must not get through.
  const statements = (Object.values(t.findResources('AWS::ApiGateway::RestApi'))[0] as any).Properties.Policy.Statement;
  expect(statements.some((st: any) => st.Effect === 'Deny' && st.Condition?.ArnNotLike?.['aws:PrincipalArn'])).toBe(true);
  expect(Object.keys(t.findOutputs('*')).filter((k) => k.startsWith('ApiEndpoint'))).toEqual([]);
  t.hasResourceProperties('AWS::EC2::VPCEndpoint', { PrivateDnsEnabled: false, VpcEndpointType: 'Interface' });
  // The NLB has no inbound rules and enforces them on non-PrivateLink traffic: only API Gateway gets through.
  t.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', {
    Type: 'network', Scheme: 'internal', EnforceSecurityGroupInboundRulesOnPrivateLinkTraffic: 'off',
  });
  t.hasResourceProperties('AWS::EC2::SecurityGroup', {
    GroupDescription: Match.stringLikeRegexp('memory NLB'), SecurityGroupIngress: Match.absent(),
  });
  t.hasOutput('MemoryEndpoint', { Value: Match.objectLike({ 'Fn::Join': Match.anyValue() }) });
});

test('fail closed: the caller allow list is required outside testMode', () => {
  expect(() => synth({ memoryAllowedPrincipals: '' })).toThrow(/memoryAllowedPrincipals/);
  const { memory } = synth({ memoryAllowedPrincipals: '', testMode: 'true' });
  expect(JSON.stringify(Template.fromStack(memory).findResources('AWS::ApiGateway::RestApi'))).toContain(':role/*');
});

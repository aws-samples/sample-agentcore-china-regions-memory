#!/usr/bin/env node
import { App, Aspects, Tags } from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { BuildStack } from '../lib/build-stack';
import { loadConfig } from '../lib/config';
import { FoundationStack } from '../lib/foundation-stack';
import { MemoryStack } from '../lib/memory-stack';

const app = new App();
const cfg = loadConfig(app.node);
// Deploy with an aws-cn profile, e.g. `cdk deploy --all --profile <cn-profile>`; region comes from the profile.
const env = { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION };
const name = (s: string) => `${cfg.prefix}-${s}`;

new BuildStack(app, name('build'), { env, config: cfg });
const foundation = new FoundationStack(app, name('foundation'), { env, config: cfg });
// -c enableMemory=false deploys only the build and foundation stacks (no Aurora, no Memory service).
if (cfg.enableMemory) new MemoryStack(app, name('memory'), { env, config: cfg, foundation });

Tags.of(app).add('project', cfg.prefix);
// cdk_nag AWS Solutions checks run on every synth; unsuppressed findings fail it. Suppressions carry their reason in the stack code.
Aspects.of(app).add(new AwsSolutionsChecks({ verbose: true }));

import {defineConfig} from '@playwright/test';
import path from 'node:path';
if (!process.env.CLIPINTEL_TEST_ROOT) throw new Error('Use npm run test:e2e to isolate generated files.');
export default defineConfig({
  testDir:process.env.CLIPINTEL_TEST_SPEC_DIR??'tests/e2e',workers:1,fullyParallel:false,retries:0,timeout:180000,
  expect:{timeout:12000},reporter:'list',
  outputDir:path.join(process.env.CLIPINTEL_TEST_ROOT,'results'),
  use:{baseURL:process.env.CLIPINTEL_TEST_WEB_ORIGIN??'http://127.0.0.1:3000',headless:true,actionTimeout:12000,trace:'retain-on-failure',screenshot:'only-on-failure'},
  projects:[{name:'chromium',use:{browserName:'chromium',channel:'chrome'}}]
});

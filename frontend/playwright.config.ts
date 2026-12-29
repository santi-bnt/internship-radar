import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  reporter: [["list"]],
  use: {
    baseURL: "http://127.0.0.1:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    ...devices["Desktop Chrome"],
  },
  webServer: {
    command: "npm run dev -- --hostname 127.0.0.1",
    url: "http://127.0.0.1:3000",
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
    env: {
      LOCAL_DEVELOPMENT_MODE: "true",
      APP_ACCESS_ENABLED: "true",
      PRIMARY_USER_ID: "playwright-synthetic-owner",
      LOCAL_DEVELOPMENT_EMAIL: "playwright@example.test",
      INTERNAL_API_URL: "http://127.0.0.1:9",
      NEXTAUTH_SECRET: "playwright-only-synthetic-secret",
      NEXTAUTH_URL: "http://127.0.0.1:3000",
    },
  },
});

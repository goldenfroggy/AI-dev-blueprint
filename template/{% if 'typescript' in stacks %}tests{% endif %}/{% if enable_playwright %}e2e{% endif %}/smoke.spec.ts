import { expect, test } from "@playwright/test";

test("playwright e2e harness is configured", ({ browserName }, testInfo) => {
  expect(browserName.length).toBeGreaterThan(0);
  expect(testInfo.outputDir).toContain(".verify");
});

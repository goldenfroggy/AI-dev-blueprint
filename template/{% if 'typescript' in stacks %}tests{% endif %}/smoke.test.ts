import { describe, expect, it } from "vitest";
import { greeting } from "../src/index.js";

describe("greeting", () => {
  it("formats the greeting message", () => {
    expect(greeting("world")).toBe("Hello, world!");
  });
});

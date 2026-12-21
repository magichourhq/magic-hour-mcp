import assert from "node:assert/strict";
import test from "node:test";
import { checkedBalance } from "./balance.ts";

test("a balance check uses the full request cost and the latest balance", () => {
  for (const [available, heading] of [
    [0, "This request needs 300 more credits"],
    [200, "This request needs 100 more credits"],
    [299, "This request needs 1 more credit"],
    [300, "You have enough credits for this request"],
    [350, "You have enough credits for this request"],
  ] as const) {
    const result = checkedBalance(300, available);
    assert.equal(result.heading, heading);
    assert.ok(result.feedback.includes(`has ${available} credits`));
    assert.equal(result.feedback.includes("Ask in chat"), available >= 300);
  }
});

test("without a request cost, show only the balance and ask to check eligibility", () => {
  const result = checkedBalance(undefined, 1);
  assert.equal(result.heading, "The connected account has 1 credit");
  assert.match(result.feedback, /Ask in chat/);
});

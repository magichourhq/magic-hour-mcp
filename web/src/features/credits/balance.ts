export function creditShortfall(count: number | null) {
  return count
    ? `This request needs ${count} more credit${count === 1 ? "" : "s"}`
    : "This request needs more credits";
}

export function checkedBalance(required: unknown, available: number) {
  const balance = `The connected account has ${available} credit${available === 1 ? "" : "s"}`;
  const checkEligibility =
    "Ask in chat to check whether the original request can run.";
  if (
    typeof required !== "number" ||
    !Number.isFinite(required) ||
    required <= 0
  ) {
    return { heading: balance, feedback: checkEligibility };
  }
  if (available < required) {
    return {
      heading: creditShortfall(required - available),
      feedback: `${balance}.`,
    };
  }
  return {
    heading: "You have enough credits for this request",
    feedback: `${balance}. ${checkEligibility}`,
  };
}

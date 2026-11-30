/** The two image outputs shown side by side, in display order. One of them is always the selected output. */
export type ComparedOutputs = readonly [number, number];

/** Opens a comparison of the selected output with the one after it. */
export function startComparing(selected: number, total: number): ComparedOutputs {
  return [selected, (selected + 1) % total];
}

/** Swaps the image that is not selected for `output`, so the selected image stays where it is. */
export function compareWith(compared: ComparedOutputs, selected: number, output: number): ComparedOutputs {
  return compared[0] === selected ? [selected, output] : [output, selected];
}

/**
 * Finds both compared outputs again by path after their URLs were re-signed or reordered.
 * The comparison closes when either one no longer matches exactly one output.
 */
export function followCompared(
  compared: ComparedOutputs | null, previousPaths: readonly string[], nextPaths: readonly (string | null)[],
): ComparedOutputs | null {
  if (!compared) return null;
  const follow = (output: number): number => {
    const path = previousPaths[output];
    const isUnique = (paths: readonly (string | null)[]) => paths.filter((candidate) => candidate === path).length === 1;
    return isUnique(previousPaths) && isUnique(nextPaths) ? nextPaths.indexOf(path) : -1;
  };
  const [first, second] = [follow(compared[0]), follow(compared[1])];
  return first < 0 || second < 0 ? null : [first, second];
}

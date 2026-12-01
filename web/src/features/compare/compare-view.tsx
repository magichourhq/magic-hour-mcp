import type { ReactNode } from "react";
import "./compare.css";

/** Shows two image outputs next to each other, one `ComparePane` each. */
export function CompareView({ children }: { children: ReactNode }) {
  return <div className="compare" role="group" aria-label="Image comparison">{children}</div>;
}

/** One compared image. The pane names its image and selects it on click. */
export function ComparePane({ output, selected, onSelect, children }: {
  output: number;
  selected: boolean;
  onSelect: (output: number) => void;
  children: ReactNode;
}) {
  return (
    <div className="compare-pane" data-selected={selected || undefined}>
      {/** Selecting cancels a pending read, so a click on the image that is already selected does nothing. */}
      <button className="compare-select" type="button" aria-pressed={selected} onClick={() => { if (!selected) onSelect(output); }}>
        <span>Image {output + 1}</span>
        <span className="compare-state">{selected ? "Selected" : "Select"}</span>
      </button>
      {children}
    </div>
  );
}

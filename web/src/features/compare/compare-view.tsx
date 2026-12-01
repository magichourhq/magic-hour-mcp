import type { ReactNode } from "react";
import type { ComparedOutputs } from "./compare";
import "./compare.css";

/** Shows two image outputs next to each other. Each pane names its image and selects it on click. */
export function CompareView({ outputs, selected, onSelect, children }: {
  outputs: ComparedOutputs;
  selected: number;
  onSelect: (output: number) => void;
  children: (output: number) => ReactNode;
}) {
  return (
    <div className="compare" role="group" aria-label="Image comparison">
      {outputs.map((output, position) => {
        const isSelected = output === selected;
        return (
          <div key={position} className="compare-pane" data-selected={isSelected || undefined}>
            {/** Selecting cancels a pending read, so a click on the image that is already selected does nothing. */}
            <button className="compare-select" type="button" aria-pressed={isSelected} onClick={() => { if (!isSelected) onSelect(output); }}>
              <span>Image {output + 1}</span>
              <span className="compare-state">{isSelected ? "Selected" : "Select"}</span>
            </button>
            {children(output)}
          </div>
        );
      })}
    </div>
  );
}

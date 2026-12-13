import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import "./compare.css";

/** Images at least this wide for their height stack in a narrow card, where side by side would shrink them too far. */
const WIDE_IMAGE_RATIO = 1.5;

/** Shows two image outputs next to each other, one `ComparePane` each. */
export function CompareView({ children }: { children: ReactNode }) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [stacked, setStacked] = useState(false);

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const measure = () => {
      const images = Array.from(root.querySelectorAll("img"));
      /** While an image is still loading, the layout stays as it is, so swapping one image doesn't make the card jump. */
      if (images.length < 2 || images.some((image) => !image.naturalWidth)) return;
      setStacked(images.every((image) => image.naturalWidth >= image.naturalHeight * WIDE_IMAGE_RATIO));
    };
    measure();
    /** `load` doesn't bubble, so it is caught on its way down to the images. */
    root.addEventListener("load", measure, true);
    return () => root.removeEventListener("load", measure, true);
  }, []);

  return (
    <div ref={rootRef} className="compare" role="group" aria-label="Image comparison" data-stacked={stacked || undefined}>
      {children}
    </div>
  );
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
      <button className="compare-select" data-ph-capture-attribute-action="select_output" type="button" aria-pressed={selected} onClick={() => { if (!selected) onSelect(output); }}>
        <span>Image {output + 1}</span>
        <span className="compare-state">{selected ? "Selected" : "Select"}</span>
      </button>
      {children}
    </div>
  );
}

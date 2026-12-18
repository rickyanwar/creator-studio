/** Green frame = a person checked the photo, yellow = not checked yet; blue ring = selected now. */
export function photoFrameClass(isReviewed: boolean | undefined, isSelected: boolean): string {
  const status = isReviewed ? "border-emerald-500" : "border-amber-400";
  return `border-[3px] ${status} ${isSelected ? "ring-4 ring-sky-500" : ""}`;
}

/** Fill of the selection checkbox; blue, so it is not mistaken for the green "checked" frame. */
export const SELECTED_BOX_CLASS = "bg-sky-600 border-white text-white";

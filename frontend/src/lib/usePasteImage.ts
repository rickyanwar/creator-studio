"use client";

import { useEffect, useRef } from "react";
import { imageFromPasteEvent } from "./clipboardImage";

export interface UsePasteImageOptions {
  enabled?: boolean;
  onImage: (file: File) => void;
  onNotImage?: () => void;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest('[contenteditable="true"], [contenteditable=""]'));
}

/**
 * Listen for window "paste" events and deliver pasted image files without breaking
 * normal text pasting in inputs. Calls onNotImage when non-input paste text looks like a link.
 */
export function usePasteImage({
  enabled = true,
  onImage,
  onNotImage,
}: UsePasteImageOptions): void {
  const onImageRef = useRef(onImage);
  onImageRef.current = onImage;

  const onNotImageRef = useRef(onNotImage);
  onNotImageRef.current = onNotImage;

  useEffect(() => {
    if (!enabled) return;

    function handlePaste(e: ClipboardEvent) {
      const file = imageFromPasteEvent(e);
      if (file) {
        e.preventDefault();
        onImageRef.current(file);
        return;
      }

      if (isEditableTarget(e.target)) return;

      const text = e.clipboardData?.getData("text/plain")?.trim() ?? "";
      if (/^(http|data:)/i.test(text)) {
        onNotImageRef.current?.();
      }
    }

    window.addEventListener("paste", handlePaste);
    return () => window.removeEventListener("paste", handlePaste);
  }, [enabled]);
}

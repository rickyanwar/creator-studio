export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
export const MIN_SIDE = 500;

export type ClipboardImageErrorCode = "unsupported" | "denied";

export class ClipboardImageError extends Error {
  readonly code: ClipboardImageErrorCode;

  constructor(code: ClipboardImageErrorCode, message?: string) {
    super(message ?? code);
    this.name = "ClipboardImageError";
    this.code = code;
  }
}

/**
 * Extract the first image file from a browser paste event, or null when none is present.
 */
export function imageFromPasteEvent(e: ClipboardEvent): File | null {
  const items = e.clipboardData?.items;
  if (!items) return null;
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    if (item.kind === "file" && item.type.startsWith("image/")) {
      const file = item.getAsFile();
      if (file) return file;
    }
  }
  return null;
}

/**
 * Read the first image/* item from the async Clipboard API.
 * Throws ClipboardImageError("unsupported") if navigator.clipboard.read is missing,
 * or ClipboardImageError("denied") on NotAllowedError.
 */
export async function readClipboardImage(): Promise<File | null> {
  if (
    typeof navigator === "undefined" ||
    !navigator.clipboard ||
    typeof navigator.clipboard.read !== "function"
  ) {
    throw new ClipboardImageError("unsupported");
  }

  let items: ClipboardItems;
  try {
    items = await navigator.clipboard.read();
  } catch (err: unknown) {
    if ((err as { name?: string })?.name === "NotAllowedError") {
      throw new ClipboardImageError("denied");
    }
    throw err;
  }

  for (const item of items) {
    const imageType = item.types.find((t) => t.startsWith("image/"));
    if (!imageType) continue;
    const blob = await item.getType(imageType);
    const ext = imageType.split("/")[1]?.split("+")[0]?.replace(/[^a-z0-9]/gi, "") || "png";
    return new File([blob], `pasted-image.${ext}`, {
      type: blob.type || imageType,
    });
  }

  return null;
}

import type { GalleryImage } from "./types";

export const GALLERY_REVIEW_PAGE_SIZE = 60;
export const BULK_DELETE_MAX_IDS = 100;
export const UNDO_DELETE_DELAY_MS = 5000;

export interface PendingDeleteEntry {
  image: GalleryImage;
  index: number;
  rank?: number;
}

/**
 * Compute the next server offset for "Load more" after optimistic/committed deletions.
 * Pending deletes are already removed from `visibleCount` in the UI, while still
 * present on the server until their DELETE request completes.
 */
export function computeNextOffset(visibleCount: number, pendingDeleteCount: number): number {
  return Math.max(0, visibleCount + pendingDeleteCount);
}

/**
 * Compute the displayed total count accounting for optimistic pending deletes.
 */
export function computeDisplayTotal(serverTotal: number | null, pendingDeleteCount: number): number {
  if (serverTotal === null) return 0;
  return Math.max(0, serverTotal - pendingDeleteCount);
}

/**
 * Merge a freshly fetched page into existing visible images while skipping any
 * items currently pending deletion or already present in the grid.
 */
export function mergeGalleryPage(
  existing: GalleryImage[],
  incoming: GalleryImage[],
  pendingIds: ReadonlySet<number>
): GalleryImage[] {
  const seen = new Set(existing.map((img) => img.id));
  const merged = [...existing];
  for (const img of incoming) {
    if (pendingIds.has(img.id) || seen.has(img.id)) continue;
    seen.add(img.id);
    merged.push(img);
  }
  return merged;
}

/**
 * Remove an image from the visible list and capture its position for undo/rollback.
 */
export function removeImageForUndo(
  items: GalleryImage[],
  id: number,
  ranks?: ReadonlyMap<number, number>
): { nextItems: GalleryImage[]; entry: PendingDeleteEntry | null } {
  const index = items.findIndex((img) => img.id === id);
  if (index === -1) {
    return { nextItems: items, entry: null };
  }
  const image = items[index];
  const nextItems = [...items.slice(0, index), ...items.slice(index + 1)];
  return {
    nextItems,
    entry: {
      image,
      index,
      rank: ranks?.get(id),
    },
  };
}

/**
 * Restore an image back to its original position (using rank ordering when available,
 * or clamping to the captured index).
 */
export function restoreImageFromUndo(
  items: GalleryImage[],
  entry: PendingDeleteEntry,
  ranks?: ReadonlyMap<number, number>
): GalleryImage[] {
  if (items.some((img) => img.id === entry.image.id)) {
    return items;
  }
  const entryRank = entry.rank ?? ranks?.get(entry.image.id);
  if (entryRank !== undefined && ranks) {
    const insertAt = items.findIndex((img) => {
      const r = ranks.get(img.id);
      return r !== undefined && r > entryRank;
    });
    if (insertAt === -1) {
      return [...items, entry.image];
    }
    return [...items.slice(0, insertAt), entry.image, ...items.slice(insertAt)];
  }
  const targetIndex = Math.max(0, Math.min(entry.index, items.length));
  return [...items.slice(0, targetIndex), entry.image, ...items.slice(targetIndex)];
}

/**
 * Split IDs into chunks of at most `chunkSize` (100 per bulk-delete request).
 */
export function chunkIds(ids: number[], chunkSize: number = BULK_DELETE_MAX_IDS): number[][] {
  if (chunkSize <= 0) {
    throw new Error("chunkSize must be positive");
  }
  const chunks: number[][] = [];
  for (let i = 0; i < ids.length; i += chunkSize) {
    chunks.push(ids.slice(i, i + chunkSize));
  }
  return chunks;
}

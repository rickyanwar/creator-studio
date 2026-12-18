"use client";

import { Icon } from "@iconify/react";

interface SelectionBarProps {
  count: number;
  totalLoaded: number;
  busy?: boolean;
  allChecked: boolean;
  allFavorite: boolean;
  onToggleAll: () => void;
  onToggleChecked: () => void;
  onToggleFavorite: () => void;
  onDelete: () => void;
  onCancel: () => void;
  /** Where the bar sits; pages with a sidebar pass a sticky position inside the content. */
  className?: string;
}

export function SelectionBar({
  count,
  totalLoaded,
  busy = false,
  allChecked,
  allFavorite,
  onToggleAll,
  onToggleChecked,
  onToggleFavorite,
  onDelete,
  onCancel,
  className = "fixed bottom-0 inset-x-0 border-t",
}: SelectionBarProps) {
  const allSelected = totalLoaded > 0 && count >= totalLoaded;
  const actionsDisabled = count === 0 || busy;
  const showRemoveCheck = count > 0 && allChecked;
  const showRemoveFavorite = count > 0 && allFavorite;

  return (
    <div className={`${className} z-40 bg-surface border-line p-3`}>
      <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-2 sm:gap-3">
        <div className="flex items-center gap-2 text-sm">
          <span aria-live="polite" className="font-semibold text-text whitespace-nowrap">
            {count} selected
          </span>
          <button
            type="button"
            disabled={totalLoaded === 0 || busy}
            onClick={onToggleAll}
            className="min-h-[44px] px-3 rounded-xl border border-line bg-surface hover:bg-surface2 text-xs font-semibold text-pri-text disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer whitespace-nowrap"
          >
            {allSelected ? "Clear" : "Select all"}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={actionsDisabled}
            onClick={onToggleChecked}
            className={
              showRemoveCheck
                ? "min-h-[44px] px-3 rounded-xl border border-line bg-surface hover:bg-surface2 text-text text-sm font-medium disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer inline-flex items-center gap-1.5"
                : "min-h-[44px] px-3.5 rounded-xl bg-pri text-pri-fg text-sm font-semibold hover:opacity-90 disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer inline-flex items-center gap-1.5"
            }
          >
            <Icon
              icon={showRemoveCheck ? "solar:close-circle-linear" : "solar:check-circle-bold"}
              width={17}
            />
            <span>{showRemoveCheck ? "Remove check" : "Mark checked"}</span>
          </button>

          <button
            type="button"
            disabled={actionsDisabled}
            onClick={onToggleFavorite}
            className="min-h-[44px] px-3 rounded-xl border border-line bg-surface hover:bg-surface2 text-text text-sm font-medium disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer inline-flex items-center gap-1.5"
          >
            <Icon
              icon={showRemoveFavorite ? "solar:heart-linear" : "solar:heart-bold"}
              width={17}
              className={showRemoveFavorite ? "" : "text-bad"}
            />
            <span>{showRemoveFavorite ? "Remove favorite" : "Favorite"}</span>
          </button>

          <button
            type="button"
            disabled={actionsDisabled}
            onClick={onDelete}
            className="min-h-[44px] px-3.5 rounded-xl bg-bad text-white text-sm font-semibold hover:opacity-90 disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer inline-flex items-center gap-1.5"
          >
            <Icon icon="solar:trash-bin-trash-bold" width={17} />
            <span>Delete {count}</span>
          </button>

          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="min-h-[44px] px-3 rounded-xl border border-line bg-surface hover:bg-surface2 text-text2 hover:text-text text-sm font-medium disabled:opacity-45 disabled:cursor-not-allowed cursor-pointer"
          >
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
}

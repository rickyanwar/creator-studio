"use client";

import { Icon } from "@iconify/react";

interface FavoriteButtonProps {
  isFavorite: boolean;
  onToggle: () => void;
  labelContext?: string;
  size?: "touch" | "compact";
  className?: string;
}

export function FavoriteButton({
  isFavorite,
  onToggle,
  labelContext,
  size = "touch",
  className = "",
}: FavoriteButtonProps) {
  const ariaLabel = isFavorite
    ? `Remove ${labelContext ? `${labelContext} ` : ""}from favorites`
    : `Add ${labelContext ? `${labelContext} ` : ""}to favorites`;

  const sizeClass = size === "touch" ? "min-w-[44px] min-h-[44px]" : "w-8 h-8";

  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        onToggle();
      }}
      aria-label={ariaLabel}
      aria-pressed={isFavorite}
      title={ariaLabel}
      className={`inline-flex items-center justify-center rounded-lg transition-colors cursor-pointer ${sizeClass} ${
        isFavorite
          ? "text-bad bg-bad-soft/90 hover:bg-bad-soft"
          : "text-text2 hover:text-bad hover:bg-surface2"
      } ${className}`}
    >
      <Icon
        icon={isFavorite ? "solar:heart-bold" : "solar:heart-linear"}
        width={size === "touch" ? 20 : 16}
      />
    </button>
  );
}

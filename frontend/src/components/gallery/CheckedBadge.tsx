"use client";

import { Icon } from "@iconify/react";

interface CheckedBadgeProps {
  className?: string;
}

export function CheckedBadge({ className = "" }: CheckedBadgeProps) {
  return (
    <span
      aria-label="Checked"
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md bg-emerald-600/95 text-white text-[11px] font-semibold shadow-sm pointer-events-none ${className}`}
    >
      <Icon icon="solar:check-circle-bold" width={12} aria-hidden="true" />
      <span>Checked</span>
    </span>
  );
}

"use client";

import { useState } from "react";
import type { AppSettings } from "@/lib/types";
import { updateSettings } from "@/lib/api";

export function LocalLayoutSettingsCard({
  settings,
  onChanged,
}: {
  settings: AppSettings | undefined;
  onChanged: () => void;
}) {
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function toggle(enabled: boolean) {
    setError(null);
    setSaving(true);
    try {
      await updateSettings({ local_layout_enabled: enabled });
      onChanged();
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      setError(
        typeof detail === "string"
          ? detail
          : Array.isArray(detail)
          ? detail.map((d: { msg?: string }) => d.msg || JSON.stringify(d)).join(", ")
          : "Failed to update real photo composite settings"
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="bg-surface border border-line rounded-[14px] p-5 space-y-4">
      <div>
        <h2 className="text-base font-semibold text-text">Real photo composites</h2>
        <p className="text-xs text-text2 mt-1">
          Code places real photos and one AI edit finishes them. Used by brands that chose an image format. Falls back to the normal way when a photo is not suitable.
        </p>
      </div>

      {error && (
        <p className="text-xs text-bad bg-bad-soft rounded-lg p-2.5">{error}</p>
      )}

      <label className="flex items-center gap-3 text-sm text-text cursor-pointer">
        <input
          type="checkbox"
          className="w-4 h-4 accent-pri rounded"
          checked={settings?.local_layout_enabled ?? false}
          disabled={saving}
          onChange={(e) => toggle(e.target.checked)}
        />
        <span>Enable real photo composites</span>
      </label>
    </section>
  );
}

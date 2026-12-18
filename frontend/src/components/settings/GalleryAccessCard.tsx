"use client";

import { useEffect, useState } from "react";
import useSWR from "swr";
import { Icon } from "@iconify/react";
import { createUser, listUsers, updateUser } from "@/lib/api";
import type { ReviewerUser } from "@/lib/types";

const USERNAME_RE = /^[A-Za-z0-9._-]{3,64}$/;

function validatePassword(password: string): string | null {
  if (password.length < 10) {
    return "Password must be at least 10 characters.";
  }
  if (password.length > 72) {
    return "Password must be at most 72 characters.";
  }
  const byteLength = new TextEncoder().encode(password).length;
  if (byteLength > 72) {
    return "Password must be at most 72 bytes.";
  }
  return null;
}

function formatLastLogin(iso: string | null): string {
  if (!iso) return "Never";
  const normalized = /([zZ]|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return "Never";
  return d.toLocaleString([], {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function extractApiError(err: unknown, fallback: string): string {
  const status = (err as { response?: { status?: number } })?.response?.status;
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (status === 409) {
    return typeof detail === "string" && detail.trim() ? detail : "That username is already taken.";
  }
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((entry) => (entry as { msg?: string })?.msg)
      .filter((msg): msg is string => typeof msg === "string" && msg.trim().length > 0);
    if (msgs.length > 0) return msgs.join("; ");
  }
  return fallback;
}

export function GalleryAccessCard() {
  const {
    data: users = [],
    error: loadError,
    isLoading,
    mutate,
  } = useSWR<ReviewerUser[]>("gallery-reviewers", () => listUsers().then((r) => r.data));

  // Add reviewer form
  const [newUsername, setNewUsername] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  // Per-user active toggle & password reset
  const [togglingIds, setTogglingIds] = useState<Set<number>>(new Set());
  const [editingPwUserId, setEditingPwUserId] = useState<number | null>(null);
  const [editPassword, setEditPassword] = useState("");
  const [showEditPassword, setShowEditPassword] = useState(false);
  const [savingPw, setSavingPw] = useState(false);
  const [editPwError, setEditPwError] = useState<string | null>(null);

  useEffect(() => {
    return () => {
      setNewPassword("");
      setEditPassword("");
    };
  }, []);

  async function handleAddReviewer(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    setStatusMessage(null);

    const trimmedUsername = newUsername.trim();
    if (!USERNAME_RE.test(trimmedUsername)) {
      setFormError("Username must be 3–64 characters using letters, numbers, '.', '_' or '-'.");
      return;
    }

    const pwErr = validatePassword(newPassword);
    if (pwErr) {
      setFormError(pwErr);
      return;
    }

    setCreating(true);
    try {
      await createUser({ username: trimmedUsername, password: newPassword });
      setNewUsername("");
      setNewPassword("");
      setShowNewPassword(false);
      setStatusMessage(`Reviewer "${trimmedUsername}" added.`);
      await mutate();
    } catch (err: unknown) {
      setFormError(extractApiError(err, "Failed to create reviewer account."));
    } finally {
      setCreating(false);
    }
  }

  async function handleToggleActive(user: ReviewerUser) {
    if (togglingIds.has(user.id)) return;
    setFormError(null);
    setStatusMessage(null);
    setTogglingIds((prev) => new Set(prev).add(user.id));

    try {
      await updateUser(user.id, { is_active: !user.is_active });
      await mutate();
    } catch (err: unknown) {
      setFormError(extractApiError(err, `Failed to update status for ${user.username}.`));
    } finally {
      setTogglingIds((prev) => {
        const next = new Set(prev);
        next.delete(user.id);
        return next;
      });
    }
  }

  function openPasswordReset(userId: number) {
    setEditingPwUserId(userId);
    setEditPassword("");
    setShowEditPassword(false);
    setEditPwError(null);
  }

  function closePasswordReset() {
    setEditingPwUserId(null);
    setEditPassword("");
    setShowEditPassword(false);
    setEditPwError(null);
  }

  async function handleSavePassword(user: ReviewerUser) {
    setEditPwError(null);
    setStatusMessage(null);
    const pwErr = validatePassword(editPassword);
    if (pwErr) {
      setEditPwError(pwErr);
      return;
    }

    setSavingPw(true);
    try {
      await updateUser(user.id, { password: editPassword });
      setEditPassword("");
      setShowEditPassword(false);
      setEditingPwUserId(null);
      setStatusMessage(`Password updated for "${user.username}".`);
      await mutate();
    } catch (err: unknown) {
      setEditPwError(extractApiError(err, `Failed to update password for ${user.username}.`));
    } finally {
      setSavingPw(false);
    }
  }

  return (
    <section className="bg-surface border border-line rounded-[14px] p-5 space-y-4">
      <div>
        <h3 className="text-base font-semibold text-text">Gallery access</h3>
        <p className="text-xs text-text2 mt-1 leading-relaxed">
          Reviewers can only open the gallery: mark favorites and delete photos. Deleted photos can be restored by you.
        </p>
      </div>

      {statusMessage && (
        <div role="status" className="text-xs text-pri-text bg-pri-soft rounded-lg px-3 py-2 font-medium">
          {statusMessage}
        </div>
      )}

      {formError && (
        <div role="alert" className="text-xs text-bad bg-bad-soft rounded-lg px-3 py-2 font-medium">
          {formError}
        </div>
      )}

      {/* ── Existing reviewer accounts ── */}
      {isLoading ? (
        <div className="p-4 text-xs text-text2 flex items-center gap-2">
          <Icon icon="svg-spinners:ring-resize" width={14} />
          <span>Loading reviewer accounts…</span>
        </div>
      ) : loadError ? (
        <div className="p-3 rounded-xl bg-bad-soft/60 border border-bad/20 flex items-center justify-between gap-3">
          <span className="text-xs text-bad">Could not load reviewer accounts.</span>
          <button
            type="button"
            onClick={() => void mutate()}
            className="h-8 px-3 rounded-lg border border-line bg-surface text-text text-xs font-semibold cursor-pointer"
          >
            Retry
          </button>
        </div>
      ) : users.length === 0 ? (
        <p className="text-xs text-text2 italic">No reviewer accounts yet.</p>
      ) : (
        <div className="divide-y divide-line border border-line rounded-xl overflow-hidden">
          {users.map((u) => {
            const toggling = togglingIds.has(u.id);
            const isEditingPw = editingPwUserId === u.id;

            return (
              <div key={u.id} className="p-3.5 bg-surface space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold text-text truncate">{u.username}</span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                          u.is_active
                            ? "bg-pri-soft text-pri-text"
                            : "bg-surface2 text-text2 border border-line"
                        }`}
                      >
                        {u.is_active ? "Active" : "Inactive"}
                      </span>
                    </div>
                    <p className="text-xs text-text2 mt-0.5">
                      Last login: {formatLastLogin(u.last_login_at)}
                    </p>
                  </div>

                  <div className="flex items-center gap-2.5 shrink-0">
                    <button
                      type="button"
                      role="switch"
                      aria-checked={u.is_active}
                      aria-label={`Active status for ${u.username}`}
                      disabled={toggling}
                      onClick={() => void handleToggleActive(u)}
                      className={`relative w-11 h-6 rounded-full transition-colors cursor-pointer disabled:opacity-50 ${
                        u.is_active ? "bg-pri" : "bg-line"
                      }`}
                    >
                      <span
                        className={`absolute top-0.5 left-0.5 w-5 h-5 rounded-full bg-white transition-transform ${
                          u.is_active ? "translate-x-5" : ""
                        }`}
                      />
                    </button>

                    <button
                      type="button"
                      onClick={() => (isEditingPw ? closePasswordReset() : openPasswordReset(u.id))}
                      className="h-9 px-3 rounded-[9px] border border-line bg-surface hover:bg-surface2 text-text text-xs font-medium cursor-pointer transition-colors"
                    >
                      {isEditingPw ? "Cancel" : "Set password"}
                    </button>
                  </div>
                </div>

                {isEditingPw && (
                  <div className="pt-2 border-t border-line space-y-2">
                    <div className="flex flex-col sm:flex-row gap-2">
                      <span className="flex-1 flex items-center gap-1.5 h-9 pr-1.5 pl-3 rounded-[9px] border border-line bg-surface focus-within:border-pri">
                        <input
                          type={showEditPassword ? "text" : "password"}
                          autoComplete="new-password"
                          value={editPassword}
                          onChange={(e) => setEditPassword(e.target.value)}
                          placeholder="New password (at least 10 characters)"
                          disabled={savingPw}
                          className="flex-1 min-w-0 border-0 bg-transparent text-text text-xs outline-none"
                        />
                        <button
                          type="button"
                          onClick={() => setShowEditPassword((v) => !v)}
                          aria-label={showEditPassword ? "Hide password" : "Show password"}
                          className="h-7 px-2 rounded-md bg-surface2 text-text2 hover:text-text text-[11px] font-medium cursor-pointer"
                        >
                          {showEditPassword ? "Hide" : "Show"}
                        </button>
                      </span>
                      <button
                        type="button"
                        onClick={() => void handleSavePassword(u)}
                        disabled={savingPw || editPassword.length === 0}
                        className="h-9 px-3.5 rounded-[9px] bg-pri text-pri-fg text-xs font-semibold hover:opacity-90 disabled:opacity-50 cursor-pointer shrink-0"
                      >
                        {savingPw ? "Saving…" : "Save password"}
                      </button>
                    </div>
                    {editPwError && (
                      <p role="alert" className="text-xs text-bad">
                        {editPwError}
                      </p>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* ── Add reviewer form ── */}
      <form
        onSubmit={handleAddReviewer}
        className="bg-surface2 border border-line rounded-xl p-3.5 space-y-3"
      >
        <h4 className="text-xs font-semibold text-text uppercase tracking-wide">
          Add reviewer
        </h4>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <label className="flex flex-col gap-1 text-xs font-semibold text-text">
            Username
            <input
              type="text"
              autoComplete="off"
              value={newUsername}
              onChange={(e) => setNewUsername(e.target.value)}
              placeholder="reviewer1"
              minLength={3}
              maxLength={64}
              required
              disabled={creating}
              className="h-10 px-3 rounded-[9px] border border-line bg-surface text-text text-sm font-normal focus:outline-none focus:border-pri"
            />
          </label>

          <label className="flex flex-col gap-1 text-xs font-semibold text-text">
            Password
            <span className="flex items-center gap-1.5 h-10 pr-1.5 pl-3 rounded-[9px] border border-line bg-surface focus-within:border-pri">
              <input
                type={showNewPassword ? "text" : "password"}
                autoComplete="new-password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                placeholder="At least 10 characters"
                minLength={10}
                maxLength={72}
                required
                disabled={creating}
                className="flex-1 min-w-0 border-0 bg-transparent text-text text-sm font-normal outline-none"
              />
              <button
                type="button"
                onClick={() => setShowNewPassword((v) => !v)}
                aria-label={showNewPassword ? "Hide password" : "Show password"}
                className="h-7 px-2.5 rounded-md bg-surface2 text-text2 hover:text-text text-xs font-medium cursor-pointer"
              >
                {showNewPassword ? "Hide" : "Show"}
              </button>
            </span>
          </label>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] text-text2">
            Username: 3–64 chars (letters, numbers, . _ -). Password: 10–72 characters.
          </span>
          <button
            type="submit"
            disabled={creating || !newUsername.trim() || !newPassword}
            className="h-9 px-4 rounded-[9px] bg-pri text-pri-fg text-xs font-semibold hover:opacity-90 disabled:opacity-50 cursor-pointer transition-opacity"
          >
            {creating ? "Adding…" : "Add reviewer"}
          </button>
        </div>
      </form>
    </section>
  );
}

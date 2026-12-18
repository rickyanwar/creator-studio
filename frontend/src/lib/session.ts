"use client";

import { useCallback, useEffect, useState } from "react";
import { getMe } from "./api";
import type { UserRole } from "./types";

export interface SessionState {
  username: string | null;
  role: UserRole | null;
  loading: boolean;
  error: string | null;
  retry: () => void;
}

/**
 * Loads GET /auth/me once per mount (or on explicit retry) and resolves the
 * authenticated user's username and role from the server without trusting localStorage.
 */
export function useSession(): SessionState {
  const [username, setUsername] = useState<string | null>(null);
  const [role, setRole] = useState<UserRole | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  const retry = useCallback(() => {
    setError(null);
    setLoading(true);
    setAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    let cancelled = false;
    const token = typeof window !== "undefined" ? localStorage.getItem("token") : null;
    if (!token) {
      setUsername(null);
      setRole(null);
      setError(null);
      setLoading(false);
      return;
    }

    setLoading(true);
    setError(null);

    getMe()
      .then((res) => {
        if (cancelled) return;
        setUsername(res.data.username);
        setRole(res.data.role);
        setError(null);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const status = (err as { response?: { status?: number } })?.response?.status;
        if (status === 401) {
          // Response interceptor in api.ts handles clearing the token and redirecting to /login.
          setUsername(null);
          setRole(null);
          setError(null);
          setLoading(false);
          return;
        }
        setUsername(null);
        setRole(null);
        setError("Could not verify your session. Please try again.");
        setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [attempt]);

  return { username, role, loading, error, retry };
}

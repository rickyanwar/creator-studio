"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { Icon } from "@iconify/react";
import Sidebar from "@/components/layout/Sidebar";
import BottomTabBar from "@/components/layout/BottomTabBar";
import TopAppBar from "@/components/layout/TopAppBar";
import { SidebarProvider, useSidebar } from "@/contexts/SidebarContext";
import { BrandFilterProvider } from "@/contexts/BrandFilterContext";
import { useSession } from "@/lib/session";

function DashboardLayoutInner({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const { collapsed } = useSidebar();
  const { role, loading, error, retry } = useSession();

  useEffect(() => {
    if (loading || error) return;
    if (!role) {
      router.replace("/login");
    } else if (role === "gallery_editor") {
      router.replace("/gallery-review");
    }
  }, [loading, error, role, router]);

  if (error) {
    return (
      <div className="min-h-screen bg-default text-text flex items-center justify-center p-6">
        <div className="card max-w-sm w-full text-center space-y-4">
          <p className="text-sm font-semibold text-text">Could not verify session</p>
          <p className="text-xs text-text2">{error}</p>
          <div className="flex items-center justify-center gap-2">
            <button type="button" onClick={retry} className="btn-primary text-xs">
              Retry
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (loading || role !== "admin") {
    return (
      <div className="min-h-screen bg-default text-text flex items-center justify-center p-6">
        <div className="flex items-center gap-2 text-sm text-text2">
          <Icon icon="svg-spinners:ring-resize" width={18} />
          <span>Loading…</span>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-screen bg-default text-text">
      {/* Fixed sidebar (desktop only) */}
      <Sidebar />

      {/* Sidebar spacer: pushes right panel past sidebar (widths stay in sync with Sidebar.tsx) */}
      <div
        className={`hidden lg:block flex-shrink-0 transition-[width] duration-300 ${
          collapsed ? "w-[80px]" : "w-[248px]"
        }`}
      />

      {/* Right panel: topbar + main content */}
      <div className="flex-1 flex flex-col min-w-0">
        <TopAppBar />

        <main className="flex-1 pb-[64px] lg:pb-0 overflow-x-clip min-w-0">
          <div className="p-4 sm:p-6 lg:p-8 max-w-7xl mx-auto">{children}</div>
        </main>
      </div>

      {/* Mobile bottom tab bar */}
      <BottomTabBar />
    </div>
  );
}

export default function DashboardLayout({ children }: { children: React.ReactNode }) {
  return (
    <SidebarProvider>
      <BrandFilterProvider>
        <DashboardLayoutInner>{children}</DashboardLayoutInner>
      </BrandFilterProvider>
    </SidebarProvider>
  );
}

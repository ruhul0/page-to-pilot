export const dynamic = "force-dynamic";

import { Activity, BookOpen, CheckCircle2, FileText, Grid2X2, Link2, LockKeyhole, LogOut, Menu, Package, Play, Plus, SlidersHorizontal, Users } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Button } from "@/components/ui/button";

function NavIcon({ name }: { name: string }) {
  const icons: Record<string, LucideIcon> = { activity: Activity, book: BookOpen, check: CheckCircle2, file: FileText, grid: Grid2X2, link: Link2, lock: LockKeyhole, logout: LogOut, menu: Menu, package: Package, play: Play, plus: Plus, sliders: SlidersHorizontal, users: Users };
  const Icon = icons[name] ?? Activity;
  return <span className="nav-icon" data-icon={name} aria-hidden="true"><Icon size={18} strokeWidth={1.8} /></span>;
}

export default function StudioPage() {
  return (
    <>
      <a className="skip" href="#main">Skip to workspace</a>
      <aside className="sidebar" id="sidebar">
        <a className="brand" href="/dashboard">
          <span className="brand-mark" aria-hidden="true">b.</span>
          <span>Beyond the Pages<small>PRODUCTION STUDIO</small></span>
        </a>
        <nav aria-label="Workspace">
          <a href="/dashboard" data-nav="home"><NavIcon name="grid" />Dashboard</a>
          <div id="channel-nav" hidden>
            <div className="workspace-label" id="channel-label">CHANNEL</div>
            <a href="/dashboard" data-nav="overview"><NavIcon name="grid" />Overview</a>
            <a href="/dashboard" data-nav="series"><NavIcon name="book" />Series<span className="nav-count" id="episode-count">—</span></a>
            <a href="/dashboard" data-nav="videos"><NavIcon name="play" />Videos</a>
            <a href="/dashboard" data-nav="reviews"><NavIcon name="check" />Review room<span className="nav-count" id="review-count">—</span></a>
            <a href="/dashboard" data-nav="feedback"><NavIcon name="file" />Feedback</a>
          </div>
          <div className="workspace-label">SHARED</div>
          <a href="/profiles" data-nav="profiles" data-admin=""><NavIcon name="users" />Channel profiles</a>
          <a href="/settings" data-nav="settings" data-admin=""><NavIcon name="sliders" />AI &amp; direction</a>
          <a href="/connections" data-nav="connections" data-admin=""><NavIcon name="link" />Connections</a>
          <a href="/roles" data-nav="roles" data-admin=""><NavIcon name="sliders" />Production roles</a>
          <a href="/packages" data-nav="packages" data-admin=""><NavIcon name="package" />Skills &amp; libraries</a>
          <a href="/pipelines" data-nav="pipelines" data-admin=""><NavIcon name="activity" />Posting pipelines</a>
          <a href="/users" data-nav="users" data-admin=""><NavIcon name="users" />User accounts</a>
          <a href="/activity" data-nav="activity"><NavIcon name="activity" />Activity</a>
        </nav>
        <div className="sidebar-bottom">
          <a href="/account" className="sidebar-logout"><NavIcon name="lock" /><span id="account-name">Your account</span></a>
          <div className="server-card"><span className="status-dot" id="worker-dot" /><div><strong id="worker-label">Connecting to VPS</strong><small>VPS · CPU production</small></div></div>
          <Button variant="ghost" className="sidebar-logout" data-action="logout"><NavIcon name="logout" />Sign out</Button>
        </div>
      </aside>
      <div className="shell">
        <header className="topbar">
          <div className="breadcrumb">
            <Button variant="ghost" size="icon" className="icon-button mobile-menu" data-action="menu" aria-label="Open navigation" aria-controls="sidebar" aria-expanded="false"><NavIcon name="menu" /></Button>
            <span id="crumbs"><strong>Dashboard</strong></span>
          </div>
          <div className="top-actions">
            <select id="channel-switcher" aria-label="Active channel" title="Active channel"><option value="">All channels</option></select>
            <span className="live-label" id="connection">Connecting</span>
            <Button className="button primary small" data-action="upload" data-write=""><NavIcon name="plus" />Upload a book</Button>
          </div>
        </header>
        <main id="main" tabIndex={-1}><div className="loading-state" role="status" aria-busy="true" aria-live="polite"><div className="skeleton-line wide" /><div className="skeleton-line" /><div className="skeleton-line narrow" /><span className="sr-only">Loading your studio…</span></div></main>
        <footer className="footer"><span>Beyond the Pages Studio</span><span id="updated">Connecting to your server</span></footer>
      </div>
      <dialog id="modal" aria-labelledby="modal-title"><div id="modal-content" /></dialog>
      <div id="toast" role="status" aria-live="polite" />
    </>
  );
}

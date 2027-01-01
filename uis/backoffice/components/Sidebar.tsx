"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  BarChart3,
  Boxes,
  ClipboardList,
  FileText,
  Gauge,
  Handshake,
  LogOut,
  Mail,
  MapPin,
  ShieldCheck,
  Star,
  TriangleAlert,
  Users,
  X,
} from "lucide-react";
import Logo from "@/components/Logo";
import { logout } from "@/lib/authenticated-fetch";
import {
  getCurrentAccount,
  isAdminRole,
  isStaffRole,
  PROFILE_UPDATED_EVENT,
  type Profile,
  type UserRole,
} from "@/lib/profile";

interface SidebarAccount {
  email: string;
  role: UserRole;
  profile: Profile;
}

export interface SidebarProps {
  /** Mobile drawer open state — ignored at the `lg` breakpoint and up,
   * where the sidebar is always visible as a static column. */
  isMobileOpen?: boolean;
  onMobileClose?: () => void;
}

function getInitials(name: string, email: string) {
  const initials = name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0])
    .join("");

  return (initials || email[0] || "?").toUpperCase();
}

const navigation: {
  name: string;
  href: string;
  icon: typeof Gauge;
  activeMatch: string[];
  staffOnly?: boolean;
  adminOnly?: boolean;
}[] = [
  { name: "Dashboard", href: "/dashboard", icon: Gauge, activeMatch: ["/dashboard"] },
  { name: "Locations", href: "/locations", icon: MapPin, activeMatch: ["/locations"] },
  { name: "Orders", href: "/orders", icon: ClipboardList, activeMatch: ["/orders"] },
  { name: "Incidents", href: "/incidents", icon: TriangleAlert, activeMatch: ["/incidents"] },
  { name: "RFP Intake", href: "/rfp-intake", icon: FileText, activeMatch: ["/rfp-intake"] },
  {
    name: "Reports",
    href: "/reports",
    icon: BarChart3,
    activeMatch: ["/reports", "/reporting", "/telemetry-report", "/sales-forecast"],
    // Both report pages call require_staff (admin/manager) endpoints —
    // hidden for everyone else so a "user"-role account never lands on a
    // link that would just reject them (see RestrictedState/useStaffGate).
    staffOnly: true,
  },
  { name: "Brasa Points", href: "/loyalty", icon: Star, activeMatch: ["/loyalty"] },
  { name: "Hiring", href: "/hiring", icon: Users, activeMatch: ["/hiring"] },
  { name: "Suppliers", href: "/suppliers", icon: Handshake, activeMatch: ["/suppliers"] },
  { name: "Inventory", href: "/inventory", icon: Boxes, activeMatch: ["/inventory"] },
  {
    name: "Registration Access",
    href: "/admin/allowed-emails",
    icon: ShieldCheck,
    activeMatch: ["/admin/allowed-emails"],
    // Who can self-register is an admin-only decision — a manager must
    // not see or reach this (see require_admin, stricter than
    // require_staff, in app/core/deps.py).
    adminOnly: true,
  },
];

export default function Sidebar({ isMobileOpen = false, onMobileClose }: SidebarProps) {
  const pathname = usePathname();
  const [account, setAccount] = useState<SidebarAccount | null>(null);
  const [accountFailed, setAccountFailed] = useState(false);

  useEffect(() => {
    let isActive = true;

    const loadAccount = () => {
      getCurrentAccount()
        .then((currentAccount) => {
          if (!isActive) return;
          setAccount(currentAccount);
          setAccountFailed(false);
        })
        .catch(() => {
          if (!isActive) return;
          // Intentionally no console.error with the raw error object here —
          // it could carry response internals we don't want surfaced even
          // to the browser devtools console. The UI fallback below is the
          // user-facing signal; that's enough for this non-critical widget.
          setAccountFailed(true);
        });
    };

    loadAccount();
    window.addEventListener(PROFILE_UPDATED_EVENT, loadAccount);

    return () => {
      isActive = false;
      window.removeEventListener(PROFILE_UPDATED_EVENT, loadAccount);
    };
  }, []);

  // Close the mobile drawer on every navigation — otherwise it stays open
  // over the newly-loaded page.
  useEffect(() => {
    onMobileClose?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pathname]);

  const displayName = account?.profile?.name?.trim() || account?.email || "Account";
  const email = account?.email ?? (accountFailed ? "Unavailable" : "Loading…");
  const initials = getInitials(account?.profile?.name?.trim() ?? "", account?.email ?? "");

  // Hidden until the role is positively known to be staff — both while
  // still loading and if the account turned out not to be staff (or the
  // check failed), so a "user"-role account never even sees the link
  // flash before disappearing.
  const isStaff = account !== null && isStaffRole(account.role);
  const isAdmin = account !== null && isAdminRole(account.role);
  const visibleNavigation = navigation.filter(
    (item) => (!item.staffOnly || isStaff) && (!item.adminOnly || isAdmin),
  );

  return (
    <>
      {/* Backdrop — mobile/tablet only, below `lg` where the sidebar
          becomes a permanent static column instead of a drawer. */}
      {isMobileOpen ? (
        <button
          type="button"
          aria-label="Close navigation"
          onClick={onMobileClose}
          className="fixed inset-0 z-30 bg-black/40 lg:hidden"
        />
      ) : null}

      <aside
        aria-label="Primary navigation"
        className={`fixed inset-y-0 left-0 z-40 flex w-55 flex-col border-r border-gray-200 bg-white text-gray-500 shadow-xl transition-transform duration-200 ease-out motion-reduce:transition-none lg:w-42 lg:translate-x-0 lg:shadow-sm ${
          isMobileOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex h-16 items-center justify-between border-b border-gray-100 px-4 sm:h-[72px]">
          <Link
            href="/dashboard"
            aria-label="Brasaland dashboard"
            title="Brasaland"
            className="flex items-center gap-2.5 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-brasa-red focus-visible:ring-offset-2"
          >
            <Logo />
            <span className="text-sm font-bold text-gray-900">Brasaland</span>
          </Link>
          <button
            type="button"
            onClick={onMobileClose}
            aria-label="Close navigation"
            className="rounded-md p-1.5 text-gray-400 outline-none hover:bg-gray-100 focus-visible:ring-2 focus-visible:ring-brasa-red lg:hidden"
          >
            <X aria-hidden="true" className="size-5" />
          </button>
        </div>

        <nav className="flex-1 overflow-y-auto py-3 sm:py-4">
          <ul className="flex flex-col gap-1.5 px-2.5">
            {visibleNavigation.map((item) => {
              const isActive = item.activeMatch.some((candidate) => pathname.startsWith(candidate));
              const Icon = item.icon;

              return (
                <li key={item.name}>
                  <Link
                    href={item.href}
                    aria-current={isActive ? "page" : undefined}
                    title={item.name}
                    className={`flex h-10 w-full items-center gap-3 rounded-md px-3 text-sm font-medium outline-none transition-colors focus-visible:ring-2 focus-visible:ring-brasa-red focus-visible:ring-offset-2 ${
                      isActive
                        ? "bg-brasa-red/10 text-brasa-red"
                        : "text-gray-500 hover:bg-gray-100 hover:text-gray-900"
                    }`}
                  >
                    <Icon
                      aria-hidden="true"
                      className="size-5 shrink-0"
                      strokeWidth={2}
                    />
                    <span>{item.name}</span>
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="border-t border-gray-100">
          <Link
            href="/account/profile"
            title="View account profile"
            aria-label={`View profile for ${displayName}`}
            className="flex items-center gap-2.5 px-4 py-3 outline-none transition-colors hover:bg-gray-50 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brasa-red"
          >
          <div
            className="flex size-9 shrink-0 items-center justify-center rounded-full bg-brasa-brown text-xs font-semibold text-white"
            aria-hidden="true"
          >
            {initials}
          </div>
          <div className="min-w-0">
            <p className="truncate text-xs font-semibold text-gray-900">{displayName}</p>
            <p className="flex items-center gap-1 text-[11px] text-gray-500">
              <Mail aria-hidden="true" className="size-3 shrink-0" />
              <span className="truncate">{email}</span>
            </p>
          </div>
        </Link>
        <button
          type="button"
          onClick={logout}
          className="flex min-h-10 w-full items-center gap-3 px-5 py-2 text-xs font-medium text-gray-500 outline-none transition-colors hover:bg-red-50 hover:text-brasa-red focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brasa-red"
        >
          <LogOut aria-hidden="true" className="size-4" />
          Log out
        </button>
        </div>
      </aside>
    </>
  );
}

import { useEffect, useState } from "react";
import {
  Check,
  ChevronDown,
  Copy,
  Plus,
  Shield,
  Terminal,
  UserPlus,
  Users,
  UserX,
  X,
} from "lucide-react";
import {
  disableAdminUser,
  provisionAdminUser,
  type AdminDrainPreview,
  type AdminUserProvisionResponse,
  type AdminUserView,
} from "@/api/adminClient";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import { cn } from "@/lib/utils";

export interface AdminUsersCardProps {
  users: AdminUserView[];
  nodes: AdminDrainPreview[];
  language: "en" | "zh";
  onUsersChanged: () => void;
}

interface UsersCopy {
  sectionTitle: string;
  addBtn: string;
  empty: string;
  roleAdmin: string;
  sourceManaged: string;
  sourceConfig: string;
  statusDisabled: string;
  noAliases: string;
  mapNodeBtn: string;
  disableBtn: string;
  disabling: string;
  modalTitle: string;
  modalHint: string;
  userIdLabel: string;
  userIdPlaceholder: string;
  nodeLabel: string;
  localUserLabel: string;
  localUserPlaceholder: string;
  displayNameLabel: string;
  displayNamePlaceholder: string;
  submitBtn: string;
  submitting: string;
  cancelBtn: string;
  closeBtn: string;
  successTitle: (userId: string, nodeId: string, localUser: string) => string;
  successHint: string;
  copyBtn: string;
  copiedBtn: string;
  addAnotherBtn: string;
  disableConfirm: (userId: string) => string;
}

const COPY_EN: UsersCopy = {
  sectionTitle: "Users & Onboarding",
  addBtn: "Add / Map User",
  empty: "No users in the allowlist yet.",
  roleAdmin: "Admin",
  sourceManaged: "Online",
  sourceConfig: "Config",
  statusDisabled: "Disabled",
  noAliases: "No node mappings",
  mapNodeBtn: "Map node",
  disableBtn: "Disable",
  disabling: "Disabling…",
  modalTitle: "Add / Map Lab User",
  modalHint:
    "Ensure the Linux account already exists on the target workstation (adduser). LabRack will register the user in Slurm (Account=lab, QOS=dev,normal) and map them on the Hub immediately with zero restarts.",
  userIdLabel: "Canonical User ID",
  userIdPlaceholder: "e.g. dave",
  nodeLabel: "Workstation",
  localUserLabel: "Local Linux Username (optional)",
  localUserPlaceholder: "Defaults to Canonical User ID",
  displayNameLabel: "Display Name (optional)",
  displayNamePlaceholder: "Defaults to existing name or User ID",
  submitBtn: "Provision & Map",
  submitting: "Provisioning…",
  cancelBtn: "Cancel",
  closeBtn: "Done",
  successTitle: (userId, nodeId, localUser) =>
    `Provisioned ${userId} on ${nodeId} (${localUser})`,
  successHint:
    "Send these two commands to the researcher to pair their browser and CLI on the workstation:",
  copyBtn: "Copy commands",
  copiedBtn: "Copied",
  addAnotherBtn: "Map another node",
  disableConfirm: (userId) =>
    `Disable managed user "${userId}" and revoke all active sessions/tokens? Fairshare and audit history are preserved.`,
};

const COPY_ZH: UsersCopy = {
  sectionTitle: "用户与快速入网",
  addBtn: "添加 / 映射用户",
  empty: "白名单中暂无用户。",
  roleAdmin: "管理员",
  sourceManaged: "在线添加",
  sourceConfig: "静态配置",
  statusDisabled: "已停用",
  noAliases: "暂无节点映射",
  mapNodeBtn: "关联节点",
  disableBtn: "停用",
  disabling: "停用中…",
  modalTitle: "添加 / 映射实验室用户",
  modalHint:
    "请先确保目标工作站已创建对应的 Linux 账号（adduser）。LabRack 将自动在目标机注册 Slurm（Account=lab, QOS=dev,normal）并立即生效，无需编辑 YAML 或重启服务。",
  userIdLabel: "规范用户 ID",
  userIdPlaceholder: "例如：dave",
  nodeLabel: "目标工作站",
  localUserLabel: "目标机 Linux 用户名（可选）",
  localUserPlaceholder: "留空则默认与规范用户 ID 相同",
  displayNameLabel: "显示名称（可选）",
  displayNamePlaceholder: "留空则沿用已有名称或用户 ID",
  submitBtn: "开通并映射",
  submitting: "开通中…",
  cancelBtn: "取消",
  closeBtn: "完成",
  successTitle: (userId, nodeId, localUser) =>
    `已在 ${nodeId} 开通并映射 ${userId}（${localUser}）`,
  successHint: "将以下两条命令发给新同学，在目标工作站执行即可激活网页与 CLI：",
  copyBtn: "复制命令",
  copiedBtn: "已复制",
  addAnotherBtn: "继续关联其他节点",
  disableConfirm: (userId) =>
    `确认停用在线用户「${userId}」并吊销其所有活跃会话与 Token？历史 Fairshare 与审计记录将保留。`,
};

export function AdminUsersCard({
  users,
  nodes,
  language,
  onUsersChanged,
}: AdminUsersCardProps) {
  const copy = language === "zh" ? COPY_ZH : COPY_EN;
  const [open, setOpen] = useState<boolean>(false);
  const [modalOpen, setModalOpen] = useState<boolean>(false);

  const [userId, setUserId] = useState<string>("");
  const [nodeId, setNodeId] = useState<string>("");
  const [localUsername, setLocalUsername] = useState<string>("");
  const [displayName, setDisplayName] = useState<string>("");
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [serverError, setServerError] = useState<string | null>(null);
  const [provisionResult, setProvisionResult] =
    useState<AdminUserProvisionResponse | null>(null);
  const [copied, setCopied] = useState<boolean>(false);
  const [disablingId, setDisablingId] = useState<string | null>(null);
  const [inlineError, setInlineError] = useState<string | null>(null);

  useEffect(() => {
    if (!nodeId && nodes.length > 0) {
      setNodeId(nodes[0].node_id);
    }
  }, [nodes, nodeId]);

  const openModalFor = (presetUser?: AdminUserView) => {
    setServerError(null);
    setProvisionResult(null);
    setCopied(false);
    if (presetUser) {
      setUserId(presetUser.user_id);
      setDisplayName(presetUser.display_name);
      setLocalUsername("");
      const unmappedNode = nodes.find((n) => !(n.node_id in presetUser.aliases));
      setNodeId(unmappedNode?.node_id ?? nodes[0]?.node_id ?? "");
    } else {
      setUserId("");
      setDisplayName("");
      setLocalUsername("");
      setNodeId(nodes[0]?.node_id ?? "");
    }
    setModalOpen(true);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanUser = userId.trim();
    const cleanNode = nodeId.trim();
    if (!cleanUser || !cleanNode) return;
    setSubmitting(true);
    setServerError(null);
    try {
      const res = await provisionAdminUser({
        user_id: cleanUser,
        node_id: cleanNode,
        local_username: localUsername.trim() || null,
        display_name: displayName.trim() || null,
      });
      setProvisionResult(res);
      setOpen(true);
      onUsersChanged();
    } catch (err) {
      setServerError(
        err instanceof Error ? err.message : "Failed to provision user",
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleCopyCommands = async () => {
    if (!provisionResult) return;
    const text = provisionResult.onboarding_commands.join("\n");
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard API may be unavailable on non-HTTPS intranet origins
    }
  };

  const handleDisable = async (targetUserId: string) => {
    if (!window.confirm(copy.disableConfirm(targetUserId))) return;
    setDisablingId(targetUserId);
    setInlineError(null);
    try {
      await disableAdminUser(targetUserId);
      onUsersChanged();
    } catch (err) {
      setInlineError(
        err instanceof Error ? err.message : "Failed to disable user",
      );
    } finally {
      setDisablingId(null);
    }
  };

  const activeCount = users.filter((u) => u.enabled).length;

  return (
    <div className="flex flex-col gap-3 border-t border-hairline px-5 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex flex-1 cursor-pointer items-center gap-2 border-0 bg-transparent p-0 text-left"
        >
          <Users
            size={14.5}
            className="text-text-secondary"
            aria-hidden="true"
          />
          <span className="text-[14.5px] font-[650] text-foreground">
            {copy.sectionTitle}
          </span>
          <Pill tone="gray" className="tabular-nums">
            {activeCount}
          </Pill>
          <ChevronDown
            size={15}
            className={cn(
              "ml-auto shrink-0 text-text-tertiary transition-transform duration-150",
              open && "rotate-180",
            )}
            aria-hidden="true"
          />
        </button>

        <Button
          type="button"
          size="sm"
          className="h-8 shrink-0"
          onClick={() => openModalFor()}
          disabled={nodes.length === 0}
        >
          <UserPlus size={13.5} aria-hidden="true" />
          <span>{copy.addBtn}</span>
        </Button>
      </div>

      {inlineError && (
        <div className="rounded-[10px] bg-tone-red-soft px-3.5 py-2 text-[12.5px] text-tone-red">
          {inlineError}
        </div>
      )}

      {open &&
        (users.length === 0 ? (
          <EmptyState>{copy.empty}</EmptyState>
        ) : (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            {users.map((u) => {
              const aliasEntries = Object.entries(u.aliases).sort(([a], [b]) =>
                a.localeCompare(b),
              );
              const isBusy = disablingId === u.user_id;
              return (
                <div
                  key={u.user_id}
                  className={cn(
                    "flex flex-col gap-2 rounded-[12px] border border-hairline bg-surface-subtle/40 px-3.5 py-2.5",
                    !u.enabled && "opacity-65",
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2">
                      <span className="truncate text-[13.5px] font-semibold text-foreground">
                        {u.display_name}
                      </span>
                      <span className="font-mono text-[12px] text-text-tertiary">
                        {u.user_id}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {u.is_admin && (
                        <Pill tone="purple" size="sm">
                          <Shield size={11} aria-hidden="true" />
                          <span>{copy.roleAdmin}</span>
                        </Pill>
                      )}
                      {!u.enabled ? (
                        <Pill tone="gray" size="sm">
                          {copy.statusDisabled}
                        </Pill>
                      ) : u.source === "managed" ? (
                        <Pill tone="blue" size="sm">
                          {copy.sourceManaged}
                        </Pill>
                      ) : (
                        <Pill tone="gray" size="sm">
                          {copy.sourceConfig}
                        </Pill>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {aliasEntries.length === 0 ? (
                        <span className="text-[11.5px] text-text-tertiary">
                          {copy.noAliases}
                        </span>
                      ) : (
                        aliasEntries.map(([nid, local]) => (
                          <span
                            key={nid}
                            className="inline-flex items-center rounded-[7px] border border-hairline bg-surface px-2 py-0.5 font-mono text-[11.5px] text-text-secondary"
                          >
                            {nid}:{local}
                          </span>
                        ))
                      )}
                    </div>

                    <div className="flex items-center gap-1.5">
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        className="h-7 px-2 text-[11.5px]"
                        disabled={nodes.length === 0 || isBusy}
                        onClick={() => openModalFor(u)}
                      >
                        <Plus size={12} aria-hidden="true" />
                        <span>{copy.mapNodeBtn}</span>
                      </Button>
                      {u.source === "managed" && u.enabled && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-[11.5px] text-tone-red hover:bg-tone-red-soft hover:text-tone-red"
                          disabled={isBusy}
                          onClick={() => void handleDisable(u.user_id)}
                        >
                          <UserX size={12} aria-hidden="true" />
                          <span>{isBusy ? copy.disabling : copy.disableBtn}</span>
                        </Button>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        ))}

      <Dialog
        open={modalOpen}
        onOpenChange={(nextOpen) => {
          if (!nextOpen && !submitting) {
            setModalOpen(false);
          }
        }}
      >
        <DialogContent
          showCloseButton={false}
          className="gap-0 overflow-hidden p-0 sm:max-w-[480px]"
        >
          <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 py-5 text-left">
            <div className="flex items-center gap-[9px]">
              <UserPlus
                size={17}
                className="text-tone-blue"
                aria-hidden="true"
              />
              <DialogTitle className="text-[18px] font-[650] tracking-[-0.02em]">
                {copy.modalTitle}
              </DialogTitle>
            </div>
            <Button
              type="button"
              variant="outline"
              size="icon"
              disabled={submitting}
              onClick={() => setModalOpen(false)}
              aria-label={copy.cancelBtn}
              title={copy.cancelBtn}
            >
              <X size={16} />
            </Button>
          </DialogHeader>

          {provisionResult ? (
            <>
              <div className="flex flex-col gap-4 px-6 py-5">
                <div className="flex items-start gap-2.5 rounded-[10px] bg-tone-green-soft px-3.5 py-3 text-[13px] text-tone-green">
                  <Check
                    size={16}
                    className="mt-0.5 shrink-0"
                    aria-hidden="true"
                  />
                  <span className="font-medium">
                    {copy.successTitle(
                      provisionResult.user.user_id,
                      provisionResult.node_id,
                      provisionResult.local_username,
                    )}
                  </span>
                </div>

                <p className="text-[13px] leading-relaxed text-text-secondary">
                  {copy.successHint}
                </p>

                <div className="flex flex-col gap-2 rounded-[12px] border border-hairline bg-surface-subtle p-3.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-[0.04em] text-text-tertiary">
                      <Terminal size={12} aria-hidden="true" />
                      <span>{provisionResult.node_id}</span>
                    </span>
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="h-7 px-2.5 text-[11.5px]"
                      onClick={() => void handleCopyCommands()}
                    >
                      {copied ? (
                        <Check size={12} aria-hidden="true" />
                      ) : (
                        <Copy size={12} aria-hidden="true" />
                      )}
                      <span>{copied ? copy.copiedBtn : copy.copyBtn}</span>
                    </Button>
                  </div>
                  <pre className="m-0 overflow-x-auto font-mono text-[12.5px] leading-relaxed text-foreground">
                    {provisionResult.onboarding_commands.join("\n")}
                  </pre>
                </div>
              </div>

              <DialogFooter className="flex flex-row items-center justify-end gap-2 border-t border-hairline px-6 py-4">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => openModalFor(provisionResult.user)}
                >
                  {copy.addAnotherBtn}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  onClick={() => setModalOpen(false)}
                >
                  {copy.closeBtn}
                </Button>
              </DialogFooter>
            </>
          ) : (
            <form onSubmit={(e) => void handleSubmit(e)}>
              <div className="flex flex-col gap-4 px-6 py-5">
                <p className="m-0 rounded-[10px] bg-surface-subtle px-3.5 py-2.5 text-[12.5px] leading-relaxed text-text-secondary">
                  {copy.modalHint}
                </p>

                {serverError && (
                  <div className="rounded-[10px] bg-tone-red-soft px-3.5 py-2.5 text-[12.5px] leading-relaxed text-tone-red">
                    {serverError}
                  </div>
                )}

                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {copy.userIdLabel}
                  </span>
                  <Input
                    type="text"
                    required
                    maxLength={64}
                    value={userId}
                    onChange={(e) => setUserId(e.target.value)}
                    placeholder={copy.userIdPlaceholder}
                    className="font-mono"
                  />
                </label>

                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {copy.nodeLabel}
                  </span>
                  <select
                    value={nodeId}
                    onChange={(e) => setNodeId(e.target.value)}
                    required
                    className="h-9 w-full rounded-[8px] border border-hairline bg-surface px-3 text-[13.5px] text-foreground focus:border-tone-blue focus:outline-none"
                  >
                    {nodes.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.display_name} ({n.node_id})
                      </option>
                    ))}
                  </select>
                </label>

                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {copy.localUserLabel}
                  </span>
                  <Input
                    type="text"
                    maxLength={64}
                    value={localUsername}
                    onChange={(e) => setLocalUsername(e.target.value)}
                    placeholder={copy.localUserPlaceholder}
                    className="font-mono"
                  />
                </label>

                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {copy.displayNameLabel}
                  </span>
                  <Input
                    type="text"
                    maxLength={120}
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                    placeholder={copy.displayNamePlaceholder}
                  />
                </label>
              </div>

              <DialogFooter className="flex flex-row items-center justify-end gap-2 border-t border-hairline px-6 py-4">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={submitting}
                  onClick={() => setModalOpen(false)}
                >
                  {copy.cancelBtn}
                </Button>
                <Button
                  type="submit"
                  size="sm"
                  disabled={submitting || !userId.trim() || !nodeId.trim()}
                >
                  <UserPlus size={14} aria-hidden="true" />
                  <span>{submitting ? copy.submitting : copy.submitBtn}</span>
                </Button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}

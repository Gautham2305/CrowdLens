"use client";

import React, { useState } from "react";
import { useRouter } from "next/navigation";
import { Badge, Button, Confirm, Field, Notice, Outcome, Panel, Ready } from "@/components/ui";
import { apiFetch, post } from "@/lib/api";
import { when } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { type AuthMe, forgetSession } from "@/lib/session";

interface Member { id: string; name: string; email: string; role: string; joined_at: string; you: boolean }
interface Invited { id: string; email: string; role: string; expires_at: string }

const ROLES: Record<string, string> = { owner: "Owner", admin: "Admin", member: "Member" };

function Leave({ me }: { me: AuthMe }) {
  const router = useRouter();
  const action = useAction();
  const leave = () => action.run("leave", async () => {
    await apiFetch(`/api/team/members/${me.user.id}`, { method: "DELETE" });
    forgetSession();
    router.push("/login");
  });
  return (
    <>
      <Confirm trigger="Leave this workspace" title={`Leave ${me.organization.name}?`} confirm="Leave" busy={!!action.busy} onConfirm={leave}>
        You lose access at once and are signed out. The owner can invite you again.
      </Confirm>
      <Outcome of={action} />
    </>
  );
}

export function Team({ me, can }: { me: AuthMe; can: (capability: string) => boolean }) {
  const manage = can("member.manage");
  const team = useResource<{ members: Member[]; invitations: Invited[] }>(can("member.view") ? "/api/team" : null);
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("member");
  const [invitation, setInvitation] = useState<{ email: string; link: string } | null>(null);
  const action = useAction();

  const invite = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("invite", async () => {
      setInvitation(null);
      const { link } = await post<{ link: string }>("/api/team/invitations", { email, role });
      setInvitation({ email, link });
      setEmail("");
      await team.reload();
    });
  };
  const change = (key: string, path: string, init: RequestInit, done: string) => action.run(key, async () => {
    await apiFetch(path, init);
    await team.reload();
    return done;
  });

  return (
    <Panel title="People"
      description="Members read reports and decide about findings. Admins also manage projects and start runs. Only the owner handles payments, permissions, test accounts and people.">
      {!can("member.view") ? <Leave me={me} /> : (
        <Ready of={team} rows={2}>
          {({ members, invitations }) => (
            <>
              <ul className="divide-y divide-[var(--border-subtle)] border-y border-[var(--border-subtle)]" aria-label="People in this workspace">
                {members.map((person) => (
                  <li key={person.id} className="flex flex-wrap items-center gap-3 py-3">
                    <div className="min-w-48 flex-1">
                      <p className="text-sm font-medium">{person.name}{person.you && " (you)"}</p>
                      <p className="break-all text-xs text-[var(--text-muted)]">{person.email}</p>
                    </div>
                    {manage && person.role !== "owner" ? (
                      <>
                        <select aria-label={`Role of ${person.name}`} value={person.role} disabled={!!action.busy} className="w-32"
                          onChange={(event) => change(person.id, `/api/team/members/${person.id}`,
                            { method: "PATCH", body: JSON.stringify({ role: event.target.value }) },
                            `${person.name} is now ${ROLES[event.target.value].toLowerCase()} and must sign in again.`)}>
                          <option value="member">Member</option>
                          <option value="admin">Admin</option>
                        </select>
                        <Confirm trigger="Remove" label={`Remove ${person.name}`} title={`Remove ${person.name}?`} confirm="Remove" busy={!!action.busy}
                          onConfirm={() => change(person.id, `/api/team/members/${person.id}`, { method: "DELETE" }, `${person.name} no longer has access.`)}>
                          They are signed out of this workspace at once. Their notes on findings stay.
                        </Confirm>
                      </>
                    ) : <Badge>{ROLES[person.role] ?? person.role}</Badge>}
                  </li>
                ))}
                {invitations.map((item) => (
                  <li key={item.id} className="flex flex-wrap items-center gap-3 py-3">
                    <div className="min-w-48 flex-1">
                      <p className="break-all text-sm">{item.email}</p>
                      <p className="text-xs text-[var(--text-muted)]">Invited as {ROLES[item.role].toLowerCase()}. The link works until {when(item.expires_at)}.</p>
                    </div>
                    {manage && <Button aria-label={`Withdraw the invitation for ${item.email}`} disabled={!!action.busy}
                      onClick={() => change(item.id, `/api/team/invitations/${item.id}`, { method: "DELETE" }, "The invitation no longer works.")}>Withdraw</Button>}
                  </li>
                ))}
              </ul>
              {manage ? (
                <form onSubmit={invite} className="mt-4 flex flex-wrap items-end gap-3">
                  <Field label="Email address of their Google account" className="min-w-56 flex-1">
                    <input type="email" required maxLength={255} value={email} onChange={(event) => setEmail(event.target.value)} />
                  </Field>
                  <Field label="Role" className="w-32">
                    <select value={role} onChange={(event) => setRole(event.target.value)}>
                      <option value="member">Member</option>
                      <option value="admin">Admin</option>
                    </select>
                  </Field>
                  <Button type="submit" variant="primary" busy={action.busy === "invite"}>Create invitation</Button>
                </form>
              ) : <div className="mt-4"><Leave me={me} /></div>}
              {invitation && (
                <Notice tone="good" className="mt-4">
                  Send this link to {invitation.email} yourself. It works once, for that address only, for seven days. You cannot see it again.
                  <input readOnly aria-label="Invitation link" value={invitation.link} onFocus={(event) => event.target.select()} className="mt-2 font-mono text-xs" />
                  <Button className="mt-2" onClick={() => action.run("copy", async () => { await navigator.clipboard.writeText(invitation.link); return "Copied."; })}>Copy link</Button>
                </Notice>
              )}
            </>
          )}
        </Ready>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

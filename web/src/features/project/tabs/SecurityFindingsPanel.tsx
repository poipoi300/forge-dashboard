import { asSchema, useActionDescriptor } from "@/api/descriptors";
import { useAction } from "@/api/query";
import { Private, usePrivacy } from "@/components/Privacy";
import { EmptyState, QueryState, Section } from "@/components/states";
import { ActionButton } from "@/schema/ActionButton";
import { SchemaView } from "@/schema/SchemaView";

const SERVICE = "security-findings";

export function SecurityFindingsPanel({ projectId }: { projectId: string }) {
  const privacy = usePrivacy();
  const query = useAction(
    "/api/services/security-findings/actions/findings",
    { project_id: projectId },
    { follow: ["projects"] },
  );
  const descriptor = useActionDescriptor(SERVICE, "findings");
  const root = descriptor ? asSchema(descriptor.output_schema) : null;
  const findingSchema = root?.properties?.findings?.items;
  if (query.data?.inbox === null) return null;

  return (
    <Section
      title="Private security findings"
      description={
        query.data?.inbox ? (
          <>
            Report inbox under the dashboard data directory{" "}
            <Private field="SecurityFindingList.inbox">
              <code className="font-mono">{query.data.inbox}</code>
            </Private>
          </>
        ) : null
      }
      actions={
        query.data?.inbox ? (
          <ActionButton
            service={SERVICE}
            action="import-reports"
            context={{ projectId }}
            size="xs"
          />
        ) : null
      }
    >
      <QueryState query={query} rows={1} errorTitle="Security findings could not be read">
        {({ findings }) =>
          findings.length === 0 ? (
            <EmptyState title="No imported findings" />
          ) : (
            <ul className="divide-y divide-rule">
              {findings.map((finding) => (
                <li
                  key={finding.id}
                  className="flex flex-wrap items-center justify-between gap-2 py-2"
                >
                  <span className="text-sm">{finding.summary.title}</span>
                  {finding.issue_number !== null ? (
                    <a
                      className="text-xs text-info-ink hover:underline"
                      href={privacy.href(
                        "SecurityFinding.issue_url",
                        `https://github.com/${finding.repo}/issues/${finding.issue_number}`,
                      )}
                      target="_blank"
                      rel="noreferrer"
                    >
                      <Private field="SecurityFinding.issue_number" fallback="Published issue">
                        Issue #{finding.issue_number}
                      </Private>
                    </a>
                  ) : (
                    <ActionButton
                      service={SERVICE}
                      action="approve-and-publish"
                      context={{ projectId }}
                      input={{ finding_id: finding.id, approval: finding.approval }}
                      size="xs"
                      label="Review summary"
                      disabled={!root || !findingSchema}
                      preview={
                        root && findingSchema ? (
                          <SchemaView schema={findingSchema} root={root} value={finding} />
                        ) : null
                      }
                    />
                  )}
                </li>
              ))}
            </ul>
          )
        }
      </QueryState>
    </Section>
  );
}

// Rendered markdown for READMEs, launch guides, issues, notes, and transcripts.
// Links open in a new tab; raw HTML in the source is never rendered. Headings
// drop two levels: a document's "# Title" sits inside a page section and must
// not become a second page title.
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { usePrivacy } from "@/components/Privacy";
import type { PrivacyField } from "@/lib/privacy";
import { cn } from "@/lib/utils";

export function Markdown({
  children,
  className,
  field = "Markdown.content",
}: {
  children: string;
  className?: string;
  field?: PrivacyField;
}) {
  const privacy = usePrivacy();
  const blurred = privacy.isIdentifying(field);
  return (
    <div
      data-blurred={blurred ? "true" : undefined}
      data-privacy-field={blurred ? field : undefined}
      aria-hidden={blurred ? "true" : undefined}
      className={cn("prose-board", blurred && "screenshot-blur", className)}
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children: label }) =>
            blurred ? (
              <span className="underline decoration-1">{label}</span>
            ) : (
              <a href={href} target="_blank" rel="noreferrer">
                {label}
              </a>
            ),
          img: ({ src, alt }) => <img src={src} alt={blurred ? "" : (alt ?? "")} />,
          h1: ({ children: text }) => <h3>{text}</h3>,
          h2: ({ children: text }) => <h4>{text}</h4>,
          h3: ({ children: text }) => <h5>{text}</h5>,
          h4: ({ children: text }) => <h6>{text}</h6>,
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}

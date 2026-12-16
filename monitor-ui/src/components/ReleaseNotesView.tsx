import React, { useMemo } from 'react';
import { Sparkles } from 'lucide-react';
import { useI18n } from '../i18n';
import { openExternalUrl } from '../lib/desktop';
import { parseReleaseNotes, type InlineToken } from '../lib/releaseNotes';

interface ReleaseNotesViewProps {
  notes: string;
  label?: string;
}

function renderInlineTokens(tokens: InlineToken[], keyPrefix: string): React.ReactNode[] {
  return tokens.map((token, idx) => {
    const key = `${keyPrefix}-${idx}`;
    switch (token.type) {
      case 'text':
        return <React.Fragment key={key}>{token.value}</React.Fragment>;
      case 'code':
        return (
          <code key={key} className="rn-code">
            {token.value}
          </code>
        );
      case 'strong':
        return (
          <strong key={key} className="rn-strong">
            {renderInlineTokens(token.children, key)}
          </strong>
        );
      case 'link':
        return (
          <a
            key={key}
            href={token.href}
            className="rn-link"
            target="_blank"
            rel="noopener noreferrer"
            onClick={(ev) => {
              ev.preventDefault();
              void openExternalUrl(token.href);
            }}
          >
            {token.label}
          </a>
        );
    }
  });
}

export function ReleaseNotesView({ notes, label }: ReleaseNotesViewProps) {
  const { t, locale } = useI18n();
  const sections = useMemo(() => parseReleaseNotes(notes, locale), [notes, locale]);

  if (sections.length === 0) return null;

  return (
    <div className="update-release-notes" aria-label={label ?? t('desktop.releaseNotesLabel')}>
      <div className="update-release-notes-head">
        <Sparkles size={13} aria-hidden="true" className="update-release-notes-icon" />
        <span className="update-release-notes-label">{label ?? t('desktop.releaseNotesLabel')}</span>
      </div>

      <div className="rn-scroll" tabIndex={0}>
        {sections.map((section, sIdx) => (
          <div key={`sec-${sIdx}`} className="rn-section">
            {section.heading && <h4 className="rn-heading">{section.heading}</h4>}
            <ul className="rn-list" role="list">
              {section.items.map((item, iIdx) => (
                <li key={`item-${sIdx}-${iIdx}`} className="rn-item">
                  <span className="rn-bullet" aria-hidden="true" />
                  <div className="rn-item-body">
                    {item.title && <div className="rn-item-title">{item.title}</div>}
                    {item.summary.length > 0 && (
                      <p className="rn-item-desc">
                        {renderInlineTokens(item.summary, `t-${sIdx}-${iIdx}`)}
                      </p>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}

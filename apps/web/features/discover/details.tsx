import {formatKnown,formatManila,rankingSummary,safeOriginalUrl,type Candidate} from './schemas';

export function CandidateDetails({candidate}:{candidate:Candidate}){
  const original=safeOriginalUrl(candidate.url);
  const fixture=candidate.fixture||candidate.provenance==='fixture';
  const ranking=candidate.ranking&&typeof candidate.ranking==='object'?candidate.ranking as Record<string,unknown>:null;
  const factors=ranking?.factors&&typeof ranking.factors==='object'?Object.entries(ranking.factors as Record<string,unknown>):[];
  return <article className="record discovery-candidate">
    <div className="record-top"><div><p className="eyebrow">{candidate.adapter_namespace??'SOURCE DISCOVERY'}</p><h2>{candidate.title||'Untitled clip'}</h2><p className="muted">{candidate.source_labels.length?candidate.source_labels.join(' · '):'Source account unknown'}</p></div><div className="actions">{fixture?<span className="badge">Fixture data</span>:null}<span className="badge">Link-only</span></div></div>
    <p className="discovery-rank">{rankingSummary(candidate)}</p>
    <dl className="discovery-facts">
      <div><dt>Discovered · Asia/Manila</dt><dd>{formatManila(candidate.discovered_at)}</dd></div>
      <div><dt>Created · Asia/Manila</dt><dd>{formatManila(candidate.created_at)}</dd></div>
      <div><dt>Duration</dt><dd>{formatKnown(candidate.duration,' s')}</dd></div>
      <div><dt>Permitted views</dt><dd>{formatKnown(candidate.view_count)}</dd></div>
      <div><dt>Source VOD</dt><dd>{formatKnown(candidate.vod_id)}</dd></div>
      <div><dt>VOD offset</dt><dd>{formatKnown(candidate.vod_offset,' s')}</dd></div>
      <div><dt>Availability</dt><dd>{candidate.availability.replaceAll('_',' ')}</dd></div>
      <div><dt>Original discovery date</dt><dd>{candidate.discovery_date}</dd></div>
    </dl>
    <div className="actions">{original?<a href={original} target="_blank" rel="noopener noreferrer" className="discovery-link">Original source <span aria-hidden="true">↗</span></a>:<span className="muted">Original link unavailable</span>}</div>
    <details><summary>Evidence and processing states</summary><p className="hint">Ranking is preliminary. Footage permission, campaign eligibility and final human review remain separate checks.</p>
      {factors.length?<ul className="history">{factors.map(([name,factor])=>{
        const data=factor&&typeof factor==='object'?factor as Record<string,unknown>:{};
        return <li key={name}><strong>{name.replaceAll('_',' ')}</strong>: {typeof data.value==='number'?data.value:'Unknown'}{typeof data.reason==='string'?` · ${data.reason}`:''}</li>;
      })}</ul>:<p className="muted">Factor evidence is unknown.</p>}
      <dl className="discovery-facts">{Object.entries(candidate.states).map(([name,state])=><div key={name}><dt>{name.replaceAll('_',' ')}</dt><dd>{state.replaceAll('_',' ')}</dd></div>)}</dl>
    </details>
  </article>;
}

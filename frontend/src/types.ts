export interface Author {
  position?: number;
  name: string;
  dblp_pid?: string | null;
  orcid?: string | null;
  affiliations: AuthorAffiliation[];
}

export interface MatchedAuthor {
  position: number;
  name: string;
  dblp_pid: string | null;
}

export type SearchMode = "keyword" | "author";
export type SearchSort = "auto" | "relevance" | "year_desc" | "year_asc" | "updated";

export interface AuthorAffiliation {
  ordinal: number;
  institution_id: string | null;
  display_name: string;
  raw_affiliation: string | null;
  source: string;
  match_confidence: number;
}

export interface PaperInstitution {
  ordinal: number;
  institution_id: string | null;
  display_name: string;
  raw_affiliation: string | null;
  ror: string | null;
  country_code: string | null;
  institution_type: string | null;
  source: string;
}

export interface Paper {
  dblp_key: string;
  paper_id: string;
  dblp_record_key: string | null;
  publication_status: "provisional" | "published";
  metadata_source: string;
  title: string;
  title_snippet: string | null;
  authors: Author[];
  matched_authors: MatchedAuthor[];
  institutions: PaperInstitution[];
  author_names: string;
  abstract: string | null;
  abstract_snippet: string | null;
  abstract_status: string;
  venue: string;
  venue_name: string;
  area: string;
  publication_type: "conference" | "journal";
  year: number;
  record_type: string;
  record_type_label: string;
  publication_year: number | null;
  publication_venue: string | null;
  presentations: { venue: string; year: number; record_type: string }[];
  doi: string | null;
  dblp_url: string | null;
  document_url: string | null;
  pdf_url: string | null;
  abstract_source: string | null;
  abstract_source_url: string | null;
  affiliation_status: string;
  affiliation_source: string | null;
  relevance: number | null;
  content_updated_at: string | null;
  updated_today: boolean;
  is_favorite: boolean;
  favorite_folder_id: string | null;
  favorite_folder_name: string | null;
}

export interface VenueFacet {
  id: string;
  name: string;
  area: string;
  publication_type: "conference" | "journal";
  count: number;
  updated_today: boolean;
  today_update_count: number;
}

export interface Facets {
  years: number[];
  venues: VenueFacet[];
  total_papers: number;
  with_abstract: number;
  min_year: number | null;
  max_year: number | null;
}

export interface SearchResponse {
  query: string;
  mode: SearchMode;
  sort: Exclude<SearchSort, "auto">;
  year: number | null;
  venues: string[];
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
  items: Paper[];
}

export interface FavoritesResponse {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
  items: Paper[];
}

export interface FavoriteFolder {
  folder_id: string;
  name: string;
  is_default: boolean;
  created_at: string;
  updated_at: string;
  paper_count: number;
}

export interface SourceSetting {
  id: string;
  name: string;
  area: string;
  tier: string;
  publication_type: "conference" | "journal";
  dblp_slug: string;
  enabled: boolean;
  recommendation_weight: number;
  paper_count: number;
}

export interface SystemSettings {
  data_start_year: number;
  data_end_mode: "current" | "fixed";
  data_end_year: number | null;
  effective_end_year: number;
  recommendation_year_bias: number;
  auto_metadata: boolean;
  metadata_interval_hours: number;
  auto_abstracts: boolean;
  abstract_retry_days: number;
  abstract_interval_hours: number;
  auto_affiliations: boolean;
  affiliation_interval_hours: number;
  update_hour: number;
  timezone: string;
  revision: number;
  updated_at: string;
}

export interface SettingsResponse {
  settings: SystemSettings;
  sources: SourceSetting[];
}

export type JobRunStatus =
  | "running"
  | "completed"
  | "partial"
  | "failed";

export interface JobRun {
  run_id: string;
  job_type: string;
  trigger_type: string;
  status: JobRunStatus;
  started_at: string;
  completed_at: string | null;
  summary: Record<string, unknown> | null;
  error: string | null;
}

export interface JobsResponse {
  runs: JobRun[];
  pending: Array<{
    request_id: string;
    job_type: string;
    status: string;
    requested_at: string;
  }>;
}

export type DailyUpdateState =
  | "new"
  | "none"
  | "not_run"
  | "queued"
  | "running"
  | "partial"
  | "failed";

export interface DailyUpdateItem {
  job_type: "metadata_sync" | "abstract_retry" | "affiliation_sync";
  label: string;
  state: DailyUpdateState;
  message: string;
  has_new: boolean | null;
  new_count: number | null;
  run_id: string | null;
  completed_at: string | null;
}

export interface DailyUpdateDigest {
  date: string;
  timezone: string;
  generated_at: string;
  items: DailyUpdateItem[];
}

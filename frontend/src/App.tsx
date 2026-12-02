import {
  ArrowLeft,
  ArrowRight,
  Bookmark,
  BookOpenText,
  CalendarRange,
  Check,
  ChevronDown,
  ChevronUp,
  Clock3,
  Database,
  ExternalLink,
  FileText,
  Filter,
  Pencil,
  PlayCircle,
  Plus,
  RefreshCw,
  LogOut,
  Minus,
  RotateCcw,
  Save,
  Search,
  Settings,
  Shuffle,
  SlidersHorizontal,
  Trash2,
  UserRound,
  X,
} from "lucide-react";
import {
  createContext,
  FormEvent,
  Fragment,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
  ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import katex from "katex";

import LoginGate from "./LoginGate";

import type {
  DailyUpdateDigest,
  DailyUpdateItem,
  DailyUpdateState,
  Facets,
  FavoriteFolder,
  FavoritesResponse,
  JobsResponse,
  JobRunStatus,
  Paper,
  SearchMode,
  SearchResponse,
  SearchSort,
  SettingsResponse,
  SourceSetting,
  SystemSettings,
  VenueFacet,
} from "./types";

const HIGHLIGHT_START = "\u0001";
const HIGHLIGHT_END = "\u0002";
const DAILY_UPDATE_STORAGE_KEY =
  "openpaper.daily-update-reminder.last-seen-date.v1";
const AREA_LABELS: Record<string, string> = {
  ai: "人工智能",
  security: "安全",
  architecture: "体系结构",
};

const EMPTY_FACETS: Facets = {
  years: [],
  venues: [],
  total_papers: 0,
  with_abstract: 0,
  min_year: null,
  max_year: null,
};

function PaperProvenance({ paper }: { paper: Paper }) {
  const appearances = [...new Set((paper.presentations || [])
    .filter((event) => event.year !== (paper.publication_year ?? paper.year) || event.venue !== paper.venue)
    .map((event) => `${event.venue} ${event.year} 展示`))];
  return <>
    {paper.record_type !== "research" && <span className="provisional-tag">{paper.record_type_label}</span>}
    <span>{paper.venue}</span>
    <span>{paper.publication_year ? `${paper.publication_year} 发表` : `${paper.year} 展示／收录`}</span>
    {appearances.map((text) => <span key={text}>{text}</span>)}
  </>;
}

function readUrlState() {
  const params = new URLSearchParams(window.location.search);
  const parsedYear = Number(params.get("year"));
  const mode: SearchMode =
    params.get("mode") === "author" ? "author" : "keyword";
  const requestedSort = params.get("sort");
  const sort: SearchSort = ["relevance", "year_desc", "year_asc", "updated"].includes(requestedSort ?? "")
    ? requestedSort as SearchSort
    : "auto";
  return {
    query: params.get("q") ?? "",
    mode,
    sort,
    year: Number.isInteger(parsedYear) && parsedYear > 0 ? parsedYear : null,
    venues: params.getAll("venue"),
    page: Math.max(1, Number(params.get("page")) || 1),
  };
}

type SessionValue = {
  username: string;
  logout: () => Promise<void>;
};

const SessionContext = createContext<SessionValue | null>(null);

type AuthSession = {
  enabled: boolean;
  authenticated: boolean;
  username?: string;
};

function LogoutControl() {
  const session = useContext(SessionContext);
  if (!session) return null;
  return (
    <button
      type="button"
      className="header-settings"
      onClick={() => void session.logout()}
    >
      <LogOut size={18} aria-hidden="true" />
      <span>退出</span>
    </button>
  );
}

function App() {
  const [phase, setPhase] = useState<"loading" | "login" | "app">("loading");
  const [username, setUsername] = useState("");
  const [authEnabled, setAuthEnabled] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/auth/session", {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error("session");
        return (await response.json()) as AuthSession;
      })
      .then((session) => {
        setAuthEnabled(session.enabled);
        if (!session.enabled || session.authenticated) {
          setUsername(session.username ?? "");
          setPhase("app");
          return;
        }
        setPhase("login");
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") setPhase("login");
      });
    return () => controller.abort();
  }, []);

  async function logout() {
    await fetch("/api/auth/logout", { method: "POST" });
    setUsername("");
    setPhase("login");
  }

  if (phase !== "app") return <LoginGate pending={phase === "loading"} />;
  return (
    <SessionContext.Provider
      value={authEnabled ? { username, logout } : null}
    >
      <OpenPaperApp />
    </SessionContext.Provider>
  );
}

function OpenPaperApp() {
  const isSettingsPage = window.location.pathname === "/settings";
  const isFavoritesPage = window.location.pathname === "/favorites";
  return (
    <>
      {isSettingsPage ? (
        <SettingsPage />
      ) : isFavoritesPage ? (
        <FavoritesPage />
      ) : (
        <LibraryPage />
      )}
      {!isSettingsPage && <DailyUpdateReminder />}
    </>
  );
}

function DailyUpdateReminder() {
  const [digest, setDigest] = useState<DailyUpdateDigest | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetch(`/api/daily-update?_=${Date.now()}`, {
      signal: controller.signal,
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<DailyUpdateDigest>;
      })
      .then((payload) => {
        let seenDate: string | null = null;
        try {
          seenDate = window.localStorage.getItem(
            DAILY_UPDATE_STORAGE_KEY,
          );
        } catch {
          // Storage can be unavailable in hardened or private browsers.
        }
        if (seenDate === payload.date) return;
        setDigest(payload);
        try {
          window.localStorage.setItem(
            DAILY_UPDATE_STORAGE_KEY,
            payload.date,
          );
        } catch {
          // The reminder still works for this page load without persistence.
        }
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") {
          console.warn("Unable to load daily update reminder", reason);
        }
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!digest) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDigest(null);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [digest]);

  if (!digest) return null;
  return (
    <aside
      className="daily-update-reminder"
      role="region"
      aria-live="polite"
      aria-labelledby="daily-update-title"
    >
      <div className="daily-update-header">
        <div>
          <p>DAILY CHECK</p>
          <h2 id="daily-update-title">今日更新提醒</h2>
          <span>
            {formatDigestDate(digest.date)} · {digest.timezone}
          </span>
        </div>
        <button
          type="button"
          onClick={() => setDigest(null)}
          aria-label="关闭今日更新提醒"
        >
          <X size={19} aria-hidden="true" />
        </button>
      </div>
      <ul className="daily-update-list">
        {digest.items.map((item) => (
          <DailyUpdateRow key={item.job_type} item={item} />
        ))}
      </ul>
      <a className="daily-update-link" href="/settings">
        查看自动更新设置
        <ArrowRight size={16} aria-hidden="true" />
      </a>
    </aside>
  );
}

function DailyUpdateRow({ item }: { item: DailyUpdateItem }) {
  const labels: Record<DailyUpdateState, string> = {
    new: "有新数据",
    none: "无新数据",
    not_run: "未执行",
    queued: "排队中",
    running: "进行中",
    partial: "部分成功",
    failed: "失败",
  };
  const icon =
    item.job_type === "metadata_sync" ? (
      <FileText size={18} aria-hidden="true" />
    ) : item.job_type === "abstract_retry" ? (
      <RefreshCw size={18} aria-hidden="true" />
    ) : (
      <UserRound size={18} aria-hidden="true" />
    );
  return (
    <li>
      <span className="daily-update-icon">{icon}</span>
      <span className="daily-update-copy">
        <strong>{item.label}</strong>
        <small>{item.message}</small>
      </span>
      <span className={`daily-update-state is-${item.state}`}>
        {labels[item.state]}
      </span>
    </li>
  );
}

function LibraryPage() {
  const initial = useMemo(readUrlState, []);
  const [draftQuery, setDraftQuery] = useState(initial.query);
  const [query, setQuery] = useState(initial.query);
  const [mode, setMode] = useState<SearchMode>(initial.mode);
  const [sort, setSort] = useState<SearchSort>(initial.sort);
  const [year, setYear] = useState<number | null>(initial.year);
  const [venues, setVenues] = useState<string[]>(initial.venues);
  const [page, setPage] = useState(initial.page);
  const [facets, setFacets] = useState<Facets>(EMPTY_FACETS);
  const [facetsLoading, setFacetsLoading] = useState(true);
  const [results, setResults] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const [requestVersion, setRequestVersion] = useState(0);
  const [randomPaper, setRandomPaper] = useState<Paper | null>(null);
  const [randomLoading, setRandomLoading] = useState(true);
  const [randomError, setRandomError] = useState<string | null>(null);
  const [randomVersion, setRandomVersion] = useState(0);
  const [randomAbstractExpanded, setRandomAbstractExpanded] = useState(false);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const filterCloseRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/facets", { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<Facets>;
      })
      .then((payload) => {
        setFacets(payload);
        setFacetsLoading(false);
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") {
          setError(reason.message);
          setFacetsLoading(false);
        }
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setRandomAbstractExpanded(false);
    setRandomLoading(true);
    setRandomError(null);
    fetch(`/api/papers/random?_=${Date.now()}`, {
      signal: controller.signal,
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<Paper>;
      })
      .then((paper) => {
        setRandomPaper(paper);
        setRandomLoading(false);
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") {
          setRandomError(reason.message);
          setRandomLoading(false);
        }
      });
    return () => controller.abort();
  }, [randomVersion]);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams();
    if (query) params.set("q", query);
    if (mode !== "keyword") params.set("mode", mode);
    if (sort !== "auto") params.set("sort", sort);
    if (year) params.set("year", String(year));
    venues.forEach((venue) => params.append("venue", venue));
    if (page > 1) params.set("page", String(page));
    const nextUrl = params.size
      ? `${window.location.pathname}?${params.toString()}`
      : window.location.pathname;
    window.history.replaceState(null, "", nextUrl);

    const apiParams = new URLSearchParams(params);
    apiParams.set("page", String(page));
    apiParams.set("page_size", "20");
    setLoading(true);
    setError(null);
    fetch(`/api/search?${apiParams.toString()}`, {
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<SearchResponse>;
      })
      .then((payload) => {
        setResults(payload);
        setLoading(false);
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") {
          setError(reason.message);
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [mode, page, query, requestVersion, sort, venues, year]);

  useEffect(() => {
    const handleShortcut = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const isTyping =
        target?.tagName === "INPUT" ||
        target?.tagName === "TEXTAREA" ||
        target?.isContentEditable;
      if (event.key === "/" && !isTyping) {
        event.preventDefault();
        searchInputRef.current?.focus();
      }
      if (event.key === "Escape" && mobileFiltersOpen) {
        setMobileFiltersOpen(false);
      }
    };
    window.addEventListener("keydown", handleShortcut);
    return () => window.removeEventListener("keydown", handleShortcut);
  }, [mobileFiltersOpen]);

  useEffect(() => {
    if (!mobileFiltersOpen) return;
    const previousFocus = document.activeElement as HTMLElement | null;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    filterCloseRef.current?.focus();
    return () => {
      document.body.style.overflow = previousOverflow;
      previousFocus?.focus();
    };
  }, [mobileFiltersOpen]);

  function submitSearch(event: FormEvent) {
    event.preventDefault();
    setPage(1);
    setQuery(draftQuery.trim());
  }

  function changeYear(value: number | null) {
    setYear(value);
    setPage(1);
  }

  function changeMode(value: SearchMode) {
    setMode(value);
    setQuery(draftQuery.trim());
    setPage(1);
  }

  function toggleVenue(venue: string) {
    changeVenues(
      venues.includes(venue)
        ? venues.filter((item) => item !== venue)
        : [...venues, venue],
    );
  }

  function changeVenues(next: string[]) {
    setVenues([...new Set(next)]);
    setPage(1);
  }

  function resetFilters() {
    setDraftQuery("");
    setQuery("");
    setYear(null);
    setVenues([]);
    setSort("auto");
    setPage(1);
    setMobileFiltersOpen(false);
  }

  function updateFavoriteState(
    paperId: string,
    isFavorite: boolean,
    nextFolderId: string | null = null,
    folderName: string | null = null,
  ) {
    setRandomPaper((current) =>
      current?.paper_id === paperId
        ? {
            ...current,
            is_favorite: isFavorite,
            favorite_folder_id: nextFolderId,
            favorite_folder_name: folderName,
          }
        : current,
    );
    setResults((current) =>
      current
        ? {
            ...current,
            items: current.items.map((paper) =>
              paper.paper_id === paperId
                ? {
                    ...paper,
                    is_favorite: isFavorite,
                    favorite_folder_id: nextFolderId,
                    favorite_folder_name: folderName,
                  }
                : paper,
            ),
          }
        : current,
    );
  }

  const hasFilters = Boolean(query || year || venues.length || sort !== "auto");
  const canRank = mode === "keyword" && /[\p{L}\p{N}_]/u.test(query);
  const effectiveSort = sort === "auto"
    ? canRank ? "relevance" : "year_desc"
    : sort === "relevance" && !canRank ? "year_desc" : sort;
  return (
    <div className="app-shell">
      <header className="site-header">
        <div className="header-inner">
          <a className="brand" href="/" aria-label="OpenPaper 首页">
            <span className="brand-mark" aria-hidden="true">
              <img src="/favicon.svg" alt="" />
            </span>
            <span>
              <strong>OpenPaper</strong>
              <small>个人研究论文库</small>
            </span>
          </a>
          <div className="header-actions">
            <div
              className="library-status"
              aria-label="摘要收录情况"
              aria-busy={facetsLoading}
            >
              <BookOpenText size={18} aria-hidden="true" />
              <span>
                {facetsLoading ? (
                  "摘要统计载入中"
                ) : (
                  <>
                    摘要 {formatNumber(facets.with_abstract)} /{" "}
                    {formatNumber(facets.total_papers)}
                  </>
                )}
              </span>
            </div>
            <a className="header-settings header-favorites" href="/favorites">
              <Bookmark size={18} aria-hidden="true" />
              <span>收藏</span>
            </a>
            <a className="header-settings" href="/settings">
              <Settings size={18} aria-hidden="true" />
              <span>设置</span>
            </a>
            <LogoutControl />
          </div>
        </div>
      </header>

      <main className="page-container">
        <section className="discovery-card" aria-label="随机发现">
          <div className="discovery-kicker">
            <span>随机发现</span>
            <button
              type="button"
              onClick={() => setRandomVersion((value) => value + 1)}
              disabled={randomLoading}
            >
              <Shuffle size={16} aria-hidden="true" />
              换一篇
            </button>
          </div>
          {randomLoading ? (
            <div className="discovery-loading" aria-label="正在抽取论文">
              <span />
              <strong />
              <p />
            </div>
          ) : randomError ? (
            <div className="discovery-error" role="alert">
              <p>暂时无法抽取论文：{randomError}</p>
            </div>
          ) : randomPaper ? (
            <div className="discovery-content">
              <div className="paper-meta">
                <span className={`area-tag area-${randomPaper.area}`}>
                  {AREA_LABELS[randomPaper.area] ?? randomPaper.area}
                </span>
                {randomPaper.publication_status === "provisional" && (
                  <span className="provisional-tag" title="已获会议官方录用，完整题录仍在核验；核验完成后此标记自动消失。">预收录</span>
                )}
                {randomPaper.updated_today && (
                  <span className="today-update-tag">今日更新</span>
                )}
                <PaperProvenance paper={randomPaper} />
              </div>
              <h1 id="discovery-title">{randomPaper.title}</h1>
              <p className="discovery-authors">
                {randomPaper.author_names || "作者信息暂缺"}
              </p>
              <p className="discovery-abstract">
                <AcademicText
                  value={
                    (randomAbstractExpanded
                      ? randomPaper.abstract
                      : shortenAbstract(randomPaper.abstract, 300)) || ""
                  }
                />
              </p>
              <div className="discovery-actions">
                <a
                  className="discovery-link"
                  href={
                    randomPaper.document_url ||
                    randomPaper.dblp_url ||
                    "#"
                  }
                  target="_blank"
                  rel="noreferrer"
                >
                  查看论文
                  <ExternalLink size={15} aria-hidden="true" />
                </a>
                {Boolean(
                  randomPaper.abstract && randomPaper.abstract.length > 300,
                ) && (
                  <button
                    className="expand-button"
                    type="button"
                    onClick={() =>
                      setRandomAbstractExpanded((value) => !value)
                    }
                    aria-expanded={randomAbstractExpanded}
                  >
                    {randomAbstractExpanded ? "收起摘要" : "展开摘要"}
                    {randomAbstractExpanded ? (
                      <ChevronUp size={16} aria-hidden="true" />
                    ) : (
                      <ChevronDown size={16} aria-hidden="true" />
                    )}
                  </button>
                )}
                <FavoriteButton
                  paper={randomPaper}
                  onChange={updateFavoriteState}
                />
              </div>
            </div>
          ) : null}
        </section>

        <div className="search-section-title">
          <p className="eyebrow">SEARCH LIBRARY</p>
          <h2>检索论文库</h2>
        </div>
        <form className="search-panel" onSubmit={submitSearch}>
          <fieldset className="search-mode-fieldset">
            <legend>检索方式</legend>
            <div className="search-mode-switch">
              <label>
                <input
                  type="radio"
                  name="search-mode"
                  value="keyword"
                  checked={mode === "keyword"}
                  onChange={() => changeMode("keyword")}
                />
                <span className="search-mode-option">
                  <Search size={17} aria-hidden="true" />
                  关键词
                </span>
              </label>
              <label>
                <input
                  type="radio"
                  name="search-mode"
                  value="author"
                  checked={mode === "author"}
                  onChange={() => changeMode("author")}
                />
                <span className="search-mode-option">
                  <UserRound size={17} aria-hidden="true" />
                  作者
                </span>
              </label>
            </div>
          </fieldset>
          <label className="search-label" htmlFor="paper-search">
            {mode === "author" ? "作者名称" : "关键词"}
            <span>
              {mode === "author"
                ? "输入一位作者；DBLP 四位编号可选"
                : "检索论文标题与摘要"}
            </span>
          </label>
          <div className="search-controls">
            <div className="search-input-wrap">
              <Search size={20} aria-hidden="true" />
              <input
                ref={searchInputRef}
                id="paper-search"
                type="search"
                value={draftQuery}
                onChange={(event) => setDraftQuery(event.target.value)}
                placeholder={
                  mode === "author"
                    ? "例如：Tong Sun 或 Tong Sun 0006"
                    : "例如：trusted execution environment"
                }
                autoComplete="off"
              />
              <kbd aria-label="键盘快捷键">/</kbd>
            </div>
            <button className="primary-button" type="submit">
              <Search size={18} aria-hidden="true" />
              {mode === "author" ? "搜索作者论文" : "搜索论文"}
            </button>
          </div>
          <div className="quick-filters">
            <label htmlFor="year-filter">年份</label>
            <select
              id="year-filter"
              value={year ?? ""}
              onChange={(event) =>
                changeYear(
                  event.target.value ? Number(event.target.value) : null,
                )
              }
            >
              <option value="">全部年份</option>
              {facets.years.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
            <button
              className="mobile-filter-button"
              type="button"
              onClick={() => setMobileFiltersOpen(true)}
              aria-expanded={mobileFiltersOpen}
            >
              <Filter size={18} aria-hidden="true" />
              选择会议
              {venues.length > 0 && <span>{venues.length}</span>}
            </button>
            {venues.length > 0 && (
              <div className="active-venue-list" aria-label="已选择会议">
                {venues.map((venue) => (
                  <button
                    key={venue}
                    type="button"
                    onClick={() => toggleVenue(venue)}
                    aria-label={`移除 ${venue} 筛选`}
                  >
                    {venue}
                    <X size={14} aria-hidden="true" />
                  </button>
                ))}
              </div>
            )}
            {hasFilters && (
              <button className="text-button" type="button" onClick={resetFilters}>
                <RotateCcw size={14} aria-hidden="true" />
                重置检索
              </button>
            )}
          </div>
        </form>

        <div className="content-grid">
          <aside className="desktop-filters" aria-label="会议筛选">
            <FilterPanel
              facets={facets.venues}
              loading={facetsLoading}
              selected={venues}
              onToggle={toggleVenue}
              onChange={changeVenues}
              idPrefix="desktop"
            />
          </aside>

          <section id="results" className="results-panel" aria-live="polite">
            <div className="results-heading">
              <div>
                <p className="section-kicker">检索结果</p>
                <h2>
                  {loading
                    ? "正在检索…"
                    : mode === "author" && !query
                      ? "请输入一位作者"
                      : `找到 ${formatNumber(results?.total ?? 0)} 篇论文`}
                </h2>
              </div>
              <label className="sort-control" htmlFor="result-sort">
                <SlidersHorizontal size={16} aria-hidden="true" />
                <span>排序</span>
                <select
                  id="result-sort"
                  value={effectiveSort}
                  onChange={(event) => {
                    setSort(event.target.value as SearchSort);
                    setPage(1);
                  }}
                >
                  <option value="relevance" disabled={!canRank}>相关度优先</option>
                  <option value="year_desc">年份：新到旧</option>
                  <option value="year_asc">年份：旧到新</option>
                  <option value="updated">最近更新</option>
                </select>
              </label>
            </div>
            {effectiveSort === "updated" && (
              <p className="sort-helper">按题录、摘要等内容的更新时间排序。</p>
            )}

            {error ? (
              <ErrorState
                message={error}
                onRetry={() => setRequestVersion((value) => value + 1)}
              />
            ) : loading ? (
              <LoadingState />
            ) : results && results.items.length > 0 ? (
              <>
                <div className="paper-list">
                  {results.items.map((paper) => (
                    <PaperCard
                      key={paper.dblp_key}
                      paper={paper}
                      hasQuery={Boolean(query && mode === "keyword")}
                      searchMode={mode}
                      onFavoriteChange={updateFavoriteState}
                    />
                  ))}
                </div>
                <Pagination
                  page={results.page}
                  totalPages={results.total_pages}
                  onChange={(nextPage) => {
                    setPage(nextPage);
                    document.getElementById("results")?.scrollIntoView({ behavior: "smooth", block: "start" });
                  }}
                />
              </>
            ) : (
              <EmptyState
                mode={mode}
                hasQuery={Boolean(query)}
                onReset={resetFilters}
              />
            )}
          </section>
        </div>
      </main>

      <footer className="site-footer">
        <span>OpenPaper · 个人研究论文库</span>
      </footer>

      {mobileFiltersOpen && (
        <div
          className="drawer-scrim"
          role="presentation"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) {
              setMobileFiltersOpen(false);
            }
          }}
        >
          <aside
            className="filter-drawer"
            role="dialog"
            aria-modal="true"
            aria-labelledby="mobile-filter-title"
          >
            <div className="drawer-header">
              <div>
                <p className="section-kicker">筛选</p>
                <h2 id="mobile-filter-title">选择会议</h2>
              </div>
              <button
                ref={filterCloseRef}
                className="icon-button"
                type="button"
                onClick={() => setMobileFiltersOpen(false)}
                aria-label="关闭会议筛选"
              >
                <X size={22} aria-hidden="true" />
              </button>
            </div>
            <FilterPanel
              facets={facets.venues}
              loading={facetsLoading}
              selected={venues}
              onToggle={toggleVenue}
              onChange={changeVenues}
              idPrefix="mobile"
            />
            <button
              className="primary-button drawer-done"
              type="button"
              onClick={() => setMobileFiltersOpen(false)}
            >
              <Check size={18} aria-hidden="true" />
              查看结果
            </button>
          </aside>
        </div>
      )}
    </div>
  );
}

function FavoritesPage() {
  const [page, setPage] = useState(1);
  const [folderId, setFolderId] = useState<string | null>(null);
  const [folders, setFolders] = useState<FavoriteFolder[]>([]);
  const [payload, setPayload] = useState<FavoritesResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [requestVersion, setRequestVersion] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({
      page: String(page),
      page_size: "20",
    });
    if (folderId) params.set("folder_id", folderId);
    setLoading(true);
    setError(null);
    fetch("/api/favorites?" + params.toString(), {
      signal: controller.signal,
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<FavoritesResponse>;
      })
      .then((next) => {
        setPayload(next);
        setLoading(false);
      })
      .catch((reason: Error) => {
        if (reason.name !== "AbortError") {
          setError(reason.message);
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [folderId, page, requestVersion]);

  useEffect(() => {
    fetch("/api/favorite-folders", { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<FavoriteFolder[]>;
      })
      .then(setFolders)
      .catch((reason: Error) => setError(reason.message));
  }, [requestVersion]);

  async function createFolder() {
    try {
      const name = window.prompt("新建收藏夹");
      if (!name?.trim()) return;
      const response = await fetch("/api/favorite-folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      if (!response.ok) throw new Error(await readApiError(response));
      const folder = (await response.json()) as FavoriteFolder;
      setFolders((current) => [...current, folder]);
      setFolderId(folder.folder_id);
      setPage(1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "创建收藏夹失败");
    }
  }

  async function renameFolder(folder: FavoriteFolder) {
    try {
      const name = window.prompt("重命名", folder.name);
      if (!name?.trim() || name.trim() === folder.name) return;
      const response = await fetch(
        `/api/favorite-folders/${encodeURIComponent(folder.folder_id)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        },
      );
      if (!response.ok) throw new Error(await readApiError(response));
      const updated = (await response.json()) as FavoriteFolder;
      setFolders((current) =>
        current.map((item) =>
          item.folder_id === updated.folder_id ? updated : item,
        ),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "重命名收藏夹失败");
    }
  }

  async function removeFolder(folder: FavoriteFolder) {
    try {
      if (!window.confirm(`删除收藏夹“${folder.name}”？论文将移回默认收藏夹。`)) {
        return;
      }
      const response = await fetch(
        `/api/favorite-folders/${encodeURIComponent(folder.folder_id)}`,
        { method: "DELETE" },
      );
      if (!response.ok) throw new Error(await readApiError(response));
      setFolders((current) =>
        current.filter((item) => item.folder_id !== folder.folder_id),
      );
      if (folderId === folder.folder_id) setFolderId("default");
      setPage(1);
      setRequestVersion((value) => value + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "删除收藏夹失败");
    }
  }

  function updateFavoriteState(
    paperId: string,
    isFavorite: boolean,
    nextFolderId: string | null = null,
    folderName: string | null = null,
  ) {
    setPayload((current) => {
      if (!current) return current;
      if (
        isFavorite &&
        nextFolderId !== null &&
        thisFolderIsFiltered(nextFolderId)
      ) {
        const items = current.items.filter(
          (paper) => paper.paper_id !== paperId,
        );
        const total = Math.max(0, current.total - 1);
        return {
          ...current,
          items,
          total,
          total_pages: Math.max(1, Math.ceil(total / current.page_size)),
        };
      }
      if (isFavorite) {
        return {
          ...current,
          items: current.items.map((paper) =>
            paper.paper_id === paperId
              ? {
                  ...paper,
                  favorite_folder_id: nextFolderId,
                  favorite_folder_name: folderName,
                }
              : paper,
          ),
        };
      }
      const items = current.items.filter(
        (paper) => paper.paper_id !== paperId,
      );
      const total = Math.max(0, current.total - 1);
      const totalPages = Math.max(1, Math.ceil(total / current.page_size));
      return { ...current, items, total, total_pages: totalPages };
    });
  }

  function thisFolderIsFiltered(targetFolderId: string) {
    return folderId !== null && targetFolderId !== folderId;
  }

  useEffect(() => {
    if (!loading && payload && payload.items.length === 0 && page > 1) {
      setPage((current) => Math.max(1, current - 1));
    }
  }, [loading, page, payload]);

  return (
    <div className="app-shell">
      <header className="site-header">
        <div className="header-inner">
          <a className="brand" href="/" aria-label="返回 OpenPaper 首页">
            <span className="brand-mark" aria-hidden="true">
              <img src="/favicon.svg" alt="" />
            </span>
            <span>
              <strong>OpenPaper</strong>
              <small>我的收藏</small>
            </span>
          </a>
          <div className="header-actions">
            <a className="header-settings" href="/">
              <ArrowLeft size={18} aria-hidden="true" />
              <span>返回论文库</span>
            </a>
            <a className="header-settings" href="/settings">
              <Settings size={18} aria-hidden="true" />
              <span>设置</span>
            </a>
            <LogoutControl />
          </div>
        </div>
      </header>

      <main className="page-container favorites-page">
        <div className="favorites-heading">
          <p className="eyebrow">SAVED PAPERS</p>
          <h1>收藏</h1>
          <p>
            保存值得回看的论文。收藏与论文库一起持久化，不受浏览器或
            Docker 重启影响。
          </p>
        </div>

        <div className="favorites-layout">
          <aside className="favorite-folders-sidebar" aria-label="收藏夹">
            <div className="favorite-folders-heading">
              <span>收藏夹</span>
              <button
                className="icon-button"
                type="button"
                onClick={() => void createFolder()}
                aria-label="新建收藏夹"
                title="新建收藏夹"
              >
                <Plus size={17} aria-hidden="true" />
              </button>
            </div>
            <button
              className={`favorite-folder-row${folderId === null ? " is-active" : ""}`}
              type="button"
              onClick={() => {
                setFolderId(null);
                setPage(1);
              }}
            >
              <span>全部收藏</span>
              <span>{formatNumber(folders.reduce((total, folder) => total + folder.paper_count, 0))}</span>
            </button>
            {folders.map((folder) => (
              <div
                className="favorite-folder-row-wrap"
                key={folder.folder_id}
              >
                <button
                  className={`favorite-folder-row${folderId === folder.folder_id ? " is-active" : ""}`}
                  type="button"
                  onClick={() => {
                    setFolderId(folder.folder_id);
                    setPage(1);
                  }}
                >
                  <span>{folder.name}</span>
                  <span>{formatNumber(folder.paper_count)}</span>
                </button>
                {!folder.is_default && (
                  <span className="favorite-folder-actions">
                    <button
                      className="icon-button"
                      type="button"
                      onClick={() => void renameFolder(folder)}
                      aria-label={`重命名 ${folder.name}`}
                      title="重命名"
                    >
                      <Pencil size={14} aria-hidden="true" />
                    </button>
                    <button
                      className="icon-button is-danger"
                      type="button"
                      onClick={() => void removeFolder(folder)}
                      aria-label={`删除收藏夹 ${folder.name}`}
                      title="删除收藏夹"
                    >
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </span>
                )}
              </div>
            ))}
          </aside>
          <section className="favorites-results" aria-live="polite">
          <div className="results-heading">
            <div>
              <p className="section-kicker">收藏列表</p>
              <h2>
                {loading
                  ? "正在读取…"
                  : `${formatNumber(payload?.total ?? 0)} 篇论文`}
              </h2>
            </div>
          </div>
          {error ? (
            <ErrorState
              message={error}
              onRetry={() => setRequestVersion((value) => value + 1)}
            />
          ) : loading ? (
            <LoadingState />
          ) : payload && payload.items.length > 0 ? (
            <>
              <div className="paper-list">
                {payload.items.map((paper) => (
                  <PaperCard
                    key={paper.paper_id}
                    paper={paper}
                    hasQuery={false}
                    searchMode="keyword"
                    onFavoriteChange={updateFavoriteState}
                  />
                ))}
              </div>
              <Pagination
                page={payload.page}
                totalPages={payload.total_pages}
                onChange={(nextPage) => {
                  setPage(nextPage);
                  window.scrollTo({ top: 0, behavior: "smooth" });
                }}
              />
            </>
          ) : (
            <div className="state-card favorites-empty">
              <Bookmark size={30} aria-hidden="true" />
              <h3>还没有收藏论文</h3>
              <p>在检索结果或随机发现中点击“收藏”，论文会出现在这里。</p>
              <a className="secondary-button" href="/">
                返回论文库
              </a>
            </div>
          )}
          </section>
        </div>
      </main>

      <footer className="site-footer">
        <span>OpenPaper · 个人研究论文库</span>
      </footer>
    </div>
  );
}

function SettingsPage() {
  const [payload, setPayload] = useState<SettingsResponse | null>(null);
  const [draft, setDraft] = useState<SystemSettings | null>(null);
  const [sources, setSources] = useState<SourceSetting[]>([]);
  const [jobs, setJobs] = useState<JobsResponse>({
    runs: [],
    pending: [],
  });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    Promise.all([
      fetch("/api/settings").then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<SettingsResponse>;
      }),
      fetch("/api/jobs").then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<JobsResponse>;
      }),
    ])
      .then(([settingsPayload, jobPayload]) => {
        if (!active) return;
        setPayload(settingsPayload);
        setDraft({ ...settingsPayload.settings });
        setSources(settingsPayload.sources.map((source) => ({ ...source })));
        setJobs(jobPayload);
        setLoading(false);
      })
      .catch((reason: Error) => {
        if (!active) return;
        setError(reason.message);
        setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  function setSetting<K extends keyof SystemSettings>(
    key: K,
    value: SystemSettings[K],
  ) {
    setDraft((current) =>
      current ? { ...current, [key]: value } : current,
    );
    setMessage(null);
  }

  function toggleSource(sourceId: string) {
    setSources((current) => {
      const enabledCount = current.filter((source) => source.enabled).length;
      return current.map((source) =>
        source.id === sourceId
          ? {
              ...source,
              enabled:
                source.enabled && enabledCount === 1
                  ? true
                  : !source.enabled,
            }
          : source,
      );
    });
    setMessage(null);
  }

  function setRecommendationWeight(sourceId: string, value: number) {
    setSources((current) =>
      current.map((source) =>
        source.id === sourceId
          ? { ...source, recommendation_weight: value }
          : source,
      ),
    );
    setMessage(null);
  }

  function resetRecommendationPreferences() {
    setSetting("recommendation_year_bias", 0.5);
    setSources((current) =>
      current.map((source) => ({
        ...source,
        recommendation_weight: 1.0,
      })),
    );
  }

  async function saveSettings(event: FormEvent) {
    event.preventDefault();
    if (!draft) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const response = await fetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...draft,
          enabled_sources: sources
            .filter((source) => source.enabled)
            .map((source) => source.id),
          recommendation_weights: Object.fromEntries(
            sources.map((source) => [
              source.id,
              source.recommendation_weight,
            ]),
          ),
        }),
      });
      if (!response.ok) throw new Error(await readApiError(response));
      const next = (await response.json()) as SettingsResponse;
      setPayload(next);
      setDraft({ ...next.settings });
      setSources(next.sources.map((source) => ({ ...source })));
      setMessage("设置已保存，后台任务将在下一个轮询周期使用新范围。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  async function enqueueJob(jobType: string) {
    setError(null);
    setMessage(null);
    try {
      const response = await fetch(`/api/jobs/${jobType}`, {
        method: "POST",
      });
      if (!response.ok) throw new Error(await readApiError(response));
      const result = (await response.json()) as { status: string };
      setMessage(
        result.status === "already_queued"
          ? "该任务已经在队列中。"
          : "任务已加入后台队列。",
      );
      const jobsResponse = await fetch("/api/jobs");
      if (jobsResponse.ok) {
        setJobs((await jobsResponse.json()) as JobsResponse);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "任务提交失败");
    }
  }

  const groupedSources = useMemo(
    () =>
      sources.reduce<Record<string, SourceSetting[]>>((result, source) => {
        (result[source.area] ??= []).push(source);
        return result;
      }, {}),
    [sources],
  );

  return (
    <div className="app-shell">
      <header className="site-header">
        <div className="header-inner">
          <a className="brand" href="/" aria-label="返回 OpenPaper 首页">
            <span className="brand-mark" aria-hidden="true">
              <img src="/favicon.svg" alt="" />
            </span>
            <span>
              <strong>OpenPaper</strong>
              <small>系统设置</small>
            </span>
          </a>
          <div className="header-actions">
            <a className="header-settings" href="/favorites">
              <Bookmark size={18} aria-hidden="true" />
              <span>收藏</span>
            </a>
            <a className="header-settings" href="/">
              <ArrowLeft size={18} aria-hidden="true" />
              <span>返回论文库</span>
            </a>
            <LogoutControl />
          </div>
        </div>
      </header>

      <main className="settings-container">
        <div className="settings-heading">
          <p className="eyebrow">SYSTEM SETTINGS</p>
          <h1>数据范围与自动更新</h1>
          <p>
            调整只会改变检索范围和后续采集，不会自动删除已经保存的论文。
          </p>
        </div>

        {loading ? (
          <div className="settings-loading">正在读取设置…</div>
        ) : draft && payload ? (
          <form className="settings-form" onSubmit={saveSettings}>
            {error && (
              <div className="settings-notice is-error" role="alert">
                {error}
              </div>
            )}
            {message && (
              <div className="settings-notice" aria-live="polite">
                {message}
              </div>
            )}

            <section className="settings-card" aria-labelledby="range-title">
              <div className="settings-card-heading">
                <CalendarRange size={21} aria-hidden="true" />
                <div>
                  <h2 id="range-title">数据年份</h2>
                  <p>扩大范围后，Worker 会自动发现并回填缺失年份。</p>
                </div>
              </div>
              <div className="settings-fields">
                <label>
                  <span>起始年份</span>
                  <input
                    type="number"
                    min="1900"
                    max="2200"
                    value={draft.data_start_year}
                    onChange={(event) =>
                      setSetting("data_start_year", Number(event.target.value))
                    }
                  />
                </label>
                <label>
                  <span>结束年份</span>
                  <select
                    value={draft.data_end_mode}
                    onChange={(event) =>
                      setSetting(
                        "data_end_mode",
                        event.target.value as "current" | "fixed",
                      )
                    }
                  >
                    <option value="current">跟随当前年份</option>
                    <option value="fixed">固定年份</option>
                  </select>
                </label>
                {draft.data_end_mode === "fixed" && (
                  <label>
                    <span>固定到</span>
                    <input
                      type="number"
                      min={draft.data_start_year}
                      max="2200"
                      value={draft.data_end_year ?? draft.effective_end_year}
                      onChange={(event) =>
                        setSetting("data_end_year", Number(event.target.value))
                      }
                    />
                  </label>
                )}
              </div>
            </section>

            <section className="settings-card" aria-labelledby="sources-title">
              <div className="settings-card-heading">
                <Database size={21} aria-hidden="true" />
                <div>
                  <h2 id="sources-title">会议与期刊范围</h2>
                  <p>至少保留一个来源；停用不会删除已有数据。</p>
                </div>
              </div>
              <div className="settings-source-groups">
                {Object.entries(groupedSources).map(([area, areaSources]) => (
                  <fieldset key={area}>
                    <legend>{AREA_LABELS[area] ?? area}</legend>
                    <div className="settings-source-grid">
                      {areaSources.map((source) => (
                        <label className="settings-source" key={source.id}>
                          <input
                            type="checkbox"
                            checked={source.enabled}
                            onChange={() => toggleSource(source.id)}
                          />
                          <span className="custom-checkbox" aria-hidden="true">
                            {source.enabled && <Check size={14} />}
                          </span>
                          <span>
                            <strong>{source.id}</strong>
                            <small>{source.name}</small>
                          </span>
                          <em>
                            {source.publication_type === "journal"
                              ? "期刊"
                              : "会议"}
                          </em>
                        </label>
                      ))}
                    </div>
                  </fieldset>
                ))}
              </div>
            </section>

            <section
              className="settings-card recommendation-settings"
              aria-labelledby="recommendation-title"
            >
              <div className="settings-card-heading recommendation-heading">
                <SlidersHorizontal size={21} aria-hidden="true" />
                <div>
                  <h2 id="recommendation-title">随机发现偏好</h2>
                  <p>
                    仅影响首页“随机发现”；官方已录用的论文按最新文章参与推荐。
                  </p>
                </div>
                <button
                  className="recommendation-reset"
                  type="button"
                  onClick={resetRecommendationPreferences}
                >
                  <RotateCcw size={14} aria-hidden="true" />
                  恢复默认
                </button>
              </div>
              <div className="recommendation-year">
                <div>
                  <strong>年份偏好</strong>
                  <small>0.0 偏旧 · 0.5 均衡 · 1.0 偏新</small>
                </div>
                <div className="recommendation-slider">
                  <input
                    aria-label="年份偏好"
                    type="range"
                    min="0"
                    max="1"
                    step="0.1"
                    value={draft.recommendation_year_bias}
                    onChange={(event) =>
                      setSetting(
                        "recommendation_year_bias",
                        Number(event.target.value),
                      )
                    }
                  />
                  <div className="recommendation-scale" aria-hidden="true">
                    <span>老论文</span>
                    <span>均衡</span>
                    <span>新论文</span>
                  </div>
                </div>
                <output className="recommendation-year-value">
                  {draft.recommendation_year_bias.toFixed(1)} ·{" "}
                  {yearPreferenceLabel(draft.recommendation_year_bias)}
                </output>
              </div>
              <div className="recommendation-source-groups">
                {Object.entries(groupedSources).map(
                  ([area, areaSources]) => (
                    <fieldset key={area}>
                      <legend>{AREA_LABELS[area] ?? area}</legend>
                      {areaSources.map((source) => (
                        <label
                          className="recommendation-source-row"
                          key={source.id}
                        >
                          <span>
                            <strong>{source.id}</strong>
                            <small>
                              {formatNumber(source.paper_count)} 篇
                            </small>
                          </span>
                          <input
                            aria-label={`${source.id} 推荐权重`}
                            type="range"
                            min="0"
                            max="1"
                            step="0.1"
                            value={source.recommendation_weight}
                            onChange={(event) =>
                              setRecommendationWeight(
                                source.id,
                                Number(event.target.value),
                              )
                            }
                          />
                          <output className="recommendation-value">
                            {source.recommendation_weight === 0
                              ? "不推荐"
                              : source.recommendation_weight.toFixed(1)}
                          </output>
                        </label>
                      ))}
                    </fieldset>
                  ),
                )}
              </div>
            </section>

            <section className="settings-card" aria-labelledby="updates-title">
              <div className="settings-card-heading">
                <Clock3 size={21} aria-hidden="true" />
                <div>
                  <h2 id="updates-title">自动更新</h2>
                  <p>间隔从上一次成功运行完成时开始计算。</p>
                </div>
              </div>
              <div className="automation-list">
                <AutomationSetting
                  title="DBLP 新论文检查"
                  description="同步元数据，并为新增论文获取作者。"
                  checked={draft.auto_metadata}
                  interval={draft.metadata_interval_hours}
                  onChecked={(value) => setSetting("auto_metadata", value)}
                  onInterval={(value) =>
                    setSetting("metadata_interval_hours", value)
                  }
                />
                <AutomationSetting
                  title="缺失摘要重试"
                  description={`同一论文至少间隔 ${draft.abstract_retry_days} 天再次尝试。`}
                  checked={draft.auto_abstracts}
                  interval={draft.abstract_interval_hours}
                  onChecked={(value) => setSetting("auto_abstracts", value)}
                  onInterval={(value) =>
                    setSetting("abstract_interval_hours", value)
                  }
                />
                <AutomationSetting
                  title="作者机构补全"
                  description="通过 OpenAlex 补全论文发表时的作者机构。"
                  checked={draft.auto_affiliations}
                  interval={draft.affiliation_interval_hours}
                  onChecked={(value) => setSetting("auto_affiliations", value)}
                  onInterval={(value) =>
                    setSetting("affiliation_interval_hours", value)
                  }
                />
              </div>
              <details className="advanced-settings">
                <summary>高级调度设置</summary>
                <div className="settings-fields">
                  <label>
                    <span>每日运行起始小时</span>
                    <input
                      type="number"
                      min="0"
                      max="23"
                      value={draft.update_hour}
                      onChange={(event) =>
                        setSetting("update_hour", Number(event.target.value))
                      }
                    />
                  </label>
                  <label>
                    <span>摘要再次尝试间隔（天）</span>
                    <input
                      type="number"
                      min="1"
                      max="365"
                      value={draft.abstract_retry_days}
                      onChange={(event) =>
                        setSetting(
                          "abstract_retry_days",
                          Number(event.target.value),
                        )
                      }
                    />
                  </label>
                </div>
              </details>
            </section>

            <section className="settings-card" aria-labelledby="jobs-title">
              <div className="settings-card-heading">
                <PlayCircle size={21} aria-hidden="true" />
                <div>
                  <h2 id="jobs-title">立即运行与历史</h2>
                  <p>请求由独立 Worker 串行执行，不会产生并发写入。</p>
                </div>
              </div>
              <div className="job-buttons">
                <button
                  type="button"
                  onClick={() => enqueueJob("metadata_sync")}
                >
                  检查新论文
                </button>
                <button
                  type="button"
                  onClick={() => enqueueJob("abstract_retry")}
                >
                  重试缺失摘要
                </button>
                <button
                  type="button"
                  onClick={() => enqueueJob("affiliation_sync")}
                >
                  补全作者机构
                </button>
              </div>
              {jobs.pending.length > 0 && (
                <p className="pending-jobs">
                  队列中：{jobs.pending.map((job) => jobLabel(job.job_type)).join("、")}
                </p>
              )}
              <div className="job-history">
                {jobs.runs.slice(0, 6).map((run) => (
                  <div key={run.run_id}>
                    <span className={`job-status is-${run.status}`} />
                    <strong>{jobLabel(run.job_type)}</strong>
                    <time dateTime={run.started_at}>
                      {formatDateTime(run.started_at)}
                    </time>
                    <em>{jobStatusLabel(run.status)}</em>
                  </div>
                ))}
                {jobs.runs.length === 0 && <p>暂无自动任务记录。</p>}
              </div>
            </section>

            <div className="settings-save-bar">
              <span>
                当前生效范围：{draft.data_start_year}—
                {draft.data_end_mode === "current"
                  ? "当前年份"
                  : draft.data_end_year}
              </span>
              <button className="primary-button" type="submit" disabled={saving}>
                {saving ? (
                  <RefreshCw className="is-spinning" size={18} aria-hidden="true" />
                ) : (
                  <Save size={18} aria-hidden="true" />
                )}
                {saving ? "正在保存" : "保存设置"}
              </button>
            </div>
          </form>
        ) : (
          <ErrorState
            message={error || "设置不可用"}
            onRetry={() => window.location.reload()}
          />
        )}
      </main>

      <footer className="site-footer">
        <span>OpenPaper · 个人研究论文库</span>
      </footer>
    </div>
  );
}

function AutomationSetting({
  title,
  description,
  checked,
  interval,
  onChecked,
  onInterval,
}: {
  title: string;
  description: string;
  checked: boolean;
  interval: number;
  onChecked: (value: boolean) => void;
  onInterval: (value: number) => void;
}) {
  return (
    <div className="automation-setting">
      <label className="toggle-row">
        <input
          type="checkbox"
          checked={checked}
          onChange={(event) => onChecked(event.target.checked)}
        />
        <span className="toggle-track" aria-hidden="true">
          <i />
        </span>
        <span>
          <strong>{title}</strong>
          <small>{description}</small>
        </span>
      </label>
      <label className="interval-field">
        <span>每</span>
        <input
          type="number"
          min="1"
          max="8760"
          value={interval}
          disabled={!checked}
          onChange={(event) => onInterval(Number(event.target.value))}
        />
        <span>小时</span>
      </label>
    </div>
  );
}

interface FilterPanelProps {
  facets: VenueFacet[];
  loading: boolean;
  selected: string[];
  onToggle: (venue: string) => void;
  onChange: (venues: string[]) => void;
  idPrefix: string;
}

function FilterPanel({
  facets,
  loading,
  selected,
  onToggle,
  onChange,
  idPrefix,
}: FilterPanelProps) {
  const grouped = useMemo(
    () =>
      facets.reduce<Record<string, VenueFacet[]>>((result, venue) => {
        (result[venue.area] ??= []).push(venue);
        return result;
      }, {}),
    [facets],
  );

  return (
    <div className="filter-panel">
      <div className="filter-title-row">
        <div>
          <p className="section-kicker">会议范围</p>
          <h2>{loading ? "正在载入…" : selected.length ? `已选 ${selected.length} 个会议` : `全部 ${facets.length} 个会议`}</h2>
        </div>
      </div>
      {loading ? (
        <div
          className="filter-loading"
          role="status"
          aria-label="正在载入会议范围"
        >
          <span />
          <strong />
          <span />
          <strong />
          <span />
        </div>
      ) : (
        <>
          <button
            className="scope-all-button"
            type="button"
            aria-pressed={selected.length === 0}
            onClick={() => onChange([])}
          >
            <span>全部会议</span>
            {selected.length === 0 ? <Check size={16} aria-hidden="true" /> : <span>清除会议筛选</span>}
          </button>
          <p className="filter-helper">
            点击方向整组选；“仅看”可直接切换到一个会议。
          </p>
          {Object.entries(grouped).map(([area, venues]) => {
            const ids = venues.map((venue) => venue.id);
            const count = ids.filter((id) => selected.includes(id)).length;
            const allSelected = count === ids.length;
            return (
            <fieldset className="venue-group" key={area}>
              <legend>
                <button
                  type="button"
                  className="venue-group-toggle"
                  role="checkbox"
                  aria-checked={allSelected ? true : count > 0 ? "mixed" : false}
                  aria-label={`${AREA_LABELS[area] ?? area}全部会议`}
                  onClick={() => onChange(allSelected
                    ? selected.filter((id) => !ids.includes(id))
                    : [...selected, ...ids])}
                >
                  <span className={`custom-checkbox${count ? " is-active" : ""}`} aria-hidden="true">
                    {allSelected ? <Check size={14} /> : count > 0 ? <Minus size={14} /> : null}
                  </span>
                  <span>{AREA_LABELS[area] ?? area}</span>
                  <small>{count ? `${count} / ${ids.length}` : `${ids.length} 个`}</small>
                </button>
              </legend>
              {venues.map((venue) => {
                const checked = selected.includes(venue.id);
                const inputId = `${idPrefix}-venue-${venue.id}`;
                return (
                  <div className={`venue-row${checked ? " is-selected" : ""}`} key={venue.id}>
                  <label className="venue-option" htmlFor={inputId} title={venue.name}>
                    <input
                      id={inputId}
                      type="checkbox"
                      checked={checked}
                      onChange={() => onToggle(venue.id)}
                    />
                    <span className="custom-checkbox" aria-hidden="true">
                      {checked && <Check size={14} />}
                    </span>
                    <span className="venue-copy">
                      <strong>{venue.id}</strong>
                    </span>
                    <span className="venue-count-wrap">
                      {venue.updated_today && (
                        <span
                          className="venue-update-indicator"
                          role="img"
                          aria-label={`今日更新 ${venue.today_update_count} 篇`}
                          title={`今日更新 ${venue.today_update_count} 篇`}
                        >
                          <span
                            className="venue-update-dot"
                            aria-hidden="true"
                          />
                          <span className="visually-hidden">
                            今日更新 {venue.today_update_count} 篇
                          </span>
                        </span>
                      )}
                      <span className="venue-count" title="该会议在论文库中的总篇数">
                        {formatNumber(venue.count)}
                      </span>
                    </span>
                  </label>
                  <button
                    className="venue-only-button"
                    type="button"
                    aria-label={`仅看 ${venue.id}`}
                    disabled={selected.length === 1 && checked}
                    onClick={() => onChange([venue.id])}
                  >仅看</button>
                  </div>
                );
              })}
            </fieldset>
            );
          })}
        </>
      )}
    </div>
  );
}

function FavoriteButton({
  paper,
  onChange,
}: {
  paper: Paper;
  onChange?: (
    paperId: string,
    isFavorite: boolean,
    folderId?: string | null,
    folderName?: string | null,
  ) => void;
}) {
  const [isFavorite, setIsFavorite] = useState(paper.is_favorite);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [folders, setFolders] = useState<FavoriteFolder[]>([]);
  const [pickerOpen, setPickerOpen] = useState(false);
  const controlRef = useRef<HTMLDivElement>(null);
  const longPressTimerRef = useRef<number | null>(null);
  const suppressClickRef = useRef(false);

  useEffect(() => {
    setIsFavorite(paper.is_favorite);
    setError(null);
  }, [paper.is_favorite, paper.paper_id]);

  useEffect(() => {
    if (!pickerOpen || folders.length > 0) return;
    fetch("/api/favorite-folders", { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error(await readApiError(response));
        return response.json() as Promise<FavoriteFolder[]>;
      })
      .then(setFolders)
      .catch(() => undefined);
  }, [folders.length, pickerOpen]);

  useEffect(() => {
    if (!pickerOpen) return;

    function closeOnOutsidePointer(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Node && !controlRef.current?.contains(target)) {
        setPickerOpen(false);
      }
    }

    function closeOnEscape(event: KeyboardEvent) {
      if (event.key === "Escape") setPickerOpen(false);
    }

    document.addEventListener("pointerdown", closeOnOutsidePointer);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOnOutsidePointer);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [pickerOpen]);

  useEffect(() => {
    return () => {
      if (longPressTimerRef.current !== null) {
        window.clearTimeout(longPressTimerRef.current);
      }
    };
  }, []);

  function clearLongPress() {
    if (longPressTimerRef.current !== null) {
      window.clearTimeout(longPressTimerRef.current);
      longPressTimerRef.current = null;
    }
  }

  function handlePointerDown(event: ReactPointerEvent<HTMLButtonElement>) {
    if (event.button !== 0 || pending) {
      suppressClickRef.current = false;
      return;
    }
    event.currentTarget.setPointerCapture(event.pointerId);
    clearLongPress();
    longPressTimerRef.current = window.setTimeout(() => {
      longPressTimerRef.current = null;
      suppressClickRef.current = true;
      setPickerOpen(true);
    }, 500);
  }

  function handlePointerEnd(event: ReactPointerEvent<HTMLButtonElement>) {
    clearLongPress();
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  }

  function handlePointerCancel(event: ReactPointerEvent<HTMLButtonElement>) {
    suppressClickRef.current = false;
    handlePointerEnd(event);
  }

  function handleContextMenu(event: ReactMouseEvent<HTMLButtonElement>) {
    event.preventDefault();
    if (pending) return;
    suppressClickRef.current = true;
    setPickerOpen(true);
  }

  async function moveToFolder(folder: FavoriteFolder) {
    setPickerOpen(false);
    setPending(true);
    setError(null);
    try {
      const response = await fetch(
        `/api/favorites/${encodeURIComponent(paper.paper_id)}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder_id: folder.folder_id }),
        },
      );
      if (!response.ok) throw new Error(await readApiError(response));
      setIsFavorite(true);
      onChange?.(
        paper.paper_id,
        true,
        folder.folder_id,
        folder.name,
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "收藏操作失败，请重试。");
    } finally {
      setPending(false);
    }
  }

  async function toggleFavorite() {
    if (pending) return;
    const previous = isFavorite;
    const next = !previous;
    setIsFavorite(next);
    setPending(true);
    setError(null);
    try {
      const response = await fetch(
        `/api/favorites/${encodeURIComponent(paper.paper_id)}`,
        { method: next ? "PUT" : "DELETE" },
      );
      if (!response.ok) throw new Error(await readApiError(response));
      const payload = (await response.json()) as {
        paper_id: string;
        is_favorite: boolean;
        favorite_folder_id: string | null;
        favorite_folder_name: string | null;
      };
      setIsFavorite(payload.is_favorite);
      onChange?.(
        payload.paper_id,
        payload.is_favorite,
        payload.favorite_folder_id,
        payload.favorite_folder_name,
      );
    } catch (reason) {
      setIsFavorite(previous);
      setError(
        reason instanceof Error ? reason.message : "收藏操作失败，请重试。",
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="favorite-control" ref={controlRef}>
      <button
        className={`favorite-button${isFavorite ? " is-favorite" : ""}`}
        type="button"
        onClick={() => {
          if (suppressClickRef.current) {
            suppressClickRef.current = false;
            return;
          }
          void toggleFavorite();
        }}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerEnd}
        onPointerCancel={handlePointerCancel}
        onLostPointerCapture={clearLongPress}
        onContextMenu={handleContextMenu}
        disabled={pending}
        aria-pressed={isFavorite}
        aria-haspopup="menu"
        aria-expanded={pickerOpen}
        title={isFavorite ? "移动到收藏夹" : "收藏到指定收藏夹"}
        aria-label={isFavorite ? `取消收藏 ${paper.title}` : `收藏 ${paper.title}`}
      >
        <Bookmark
          size={16}
          fill={isFavorite ? "currentColor" : "none"}
          aria-hidden="true"
        />
        <span>{pending ? "保存中" : isFavorite ? "已收藏" : "收藏"}</span>
      </button>
      {pickerOpen && (
        <div className="favorite-folder-picker" role="menu">
          {folders.map((folder) => (
            <button
              key={folder.folder_id}
              type="button"
              role="menuitem"
              className={paper.favorite_folder_id === folder.folder_id ? " is-selected" : ""}
              onClick={() => void moveToFolder(folder)}
            >
              {folder.name}
            </button>
          ))}
        </div>
      )}
      {error && (
        <span className="favorite-error" role="alert">
          {error}
        </span>
      )}
    </div>
  );
}

function PaperCard({
  paper,
  hasQuery,
  searchMode,
  onFavoriteChange,
}: {
  paper: Paper;
  hasQuery: boolean;
  searchMode: SearchMode;
  onFavoriteChange?: (
    paperId: string,
    isFavorite: boolean,
    folderId?: string | null,
    folderName?: string | null,
  ) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const matchedPositions = new Set(
    paper.matched_authors.map((author) => author.position),
  );
  const abstractPreview =
    hasQuery && paper.abstract_snippet
      ? paper.abstract_snippet
      : shortenAbstract(paper.abstract);
  const canExpand = Boolean(
    paper.abstract &&
      (paper.abstract.length > 420 || paper.abstract_snippet),
  );

  return (
    <article className="paper-card">
      <div className="paper-meta">
        <span className={`area-tag area-${paper.area}`}>
          {AREA_LABELS[paper.area] ?? paper.area}
        </span>
        {paper.publication_status === "provisional" && (
          <span className="provisional-tag" title="已获会议官方录用，完整题录仍在核验；核验完成后此标记自动消失。">预收录</span>
        )}
        {paper.updated_today && (
          <span className="today-update-tag">今日更新</span>
        )}
        {paper.favorite_folder_name && (
          <span className="favorite-folder-tag">
            {paper.favorite_folder_name}
          </span>
        )}
        <PaperProvenance paper={paper} />
      </div>
      <h3>
        <AcademicText value={paper.title_snippet || paper.title} />
      </h3>
      {paper.authors.length > 0 ? (
        <p className="authors">
          {paper.authors.map((author, index) => {
            const authorPosition = author.position ?? index + 1;
            const isMatched =
              searchMode === "author" &&
              matchedPositions.has(authorPosition);
            const ordinals = [
              ...new Set(
                (author.affiliations || []).map(
                  (affiliation) => affiliation.ordinal,
                ),
              ),
            ];
            return (
              <Fragment key={`${paper.dblp_key}-${author.position ?? index}`}>
                {index > 0 && <span aria-hidden="true">, </span>}
                <span
                  className={`author-name${isMatched ? " is-match" : ""}`}
                >
                  <span>{author.name}</span>
                  {isMatched && (
                    <span className="visually-hidden">
                      （当前检索匹配作者）
                    </span>
                  )}
                  {ordinals.length > 0 && (
                    <sup
                      className="affiliation-refs"
                      aria-label={`机构 ${ordinals.join("、")}`}
                    >
                      [{ordinals.join(",")}]
                    </sup>
                  )}
                </span>
              </Fragment>
            );
          })}
        </p>
      ) : (
        <p className="authors">
          {paper.author_names || "作者信息暂缺"}
        </p>
      )}
      {paper.institutions.length > 0 && (
        <div className="institutions-line" aria-label="作者机构">
          <span className="institutions-label">机构</span>
          <ol>
            {paper.institutions.map((institution) => (
              <li key={`${paper.dblp_key}-${institution.ordinal}`}>
                <span className="institution-number" aria-hidden="true">
                  [{institution.ordinal}]
                </span>
                <span>{institution.display_name}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
      <div className="abstract-block">
        <span className="abstract-label">摘要</span>
        {paper.abstract ? (
          <p>
            <AcademicText
              value={expanded ? paper.abstract : abstractPreview || ""}
            />
          </p>
        ) : (
          <p className="missing-abstract">该论文的摘要暂未收录。</p>
        )}
      </div>
      <div className="paper-actions">
        <div className="external-links">
          {paper.dblp_url && (
            <a href={paper.dblp_url} target="_blank" rel="noreferrer">
              DBLP
              <ExternalLink size={14} aria-hidden="true" />
            </a>
          )}
          {paper.doi && (
            <a
              href={`https://doi.org/${paper.doi}`}
              target="_blank"
              rel="noreferrer"
            >
              DOI
              <ExternalLink size={14} aria-hidden="true" />
            </a>
          )}
          {(paper.pdf_url || paper.document_url) && (
            <a
              href={paper.pdf_url || paper.document_url || "#"}
              target="_blank"
              rel="noreferrer"
            >
              原文
              <FileText size={14} aria-hidden="true" />
            </a>
          )}
        </div>
        <div className="paper-action-controls">
          <FavoriteButton
            paper={paper}
            onChange={onFavoriteChange}
          />
          {canExpand && (
            <button
              className="expand-button"
              type="button"
              onClick={() => setExpanded((value) => !value)}
              aria-expanded={expanded}
            >
              {expanded ? "收起摘要" : "展开摘要"}
              {expanded ? (
                <ChevronUp size={16} aria-hidden="true" />
              ) : (
                <ChevronDown size={16} aria-hidden="true" />
              )}
            </button>
          )}
        </div>
      </div>
    </article>
  );
}

function HighlightedText({ value }: { value: string }) {
  const parts: ReactNode[] = [];
  let rest = value;
  let key = 0;
  while (rest) {
    const start = rest.indexOf(HIGHLIGHT_START);
    if (start < 0) {
      parts.push(<Fragment key={key++}>{rest}</Fragment>);
      break;
    }
    if (start > 0) {
      parts.push(<Fragment key={key++}>{rest.slice(0, start)}</Fragment>);
    }
    const afterStart = rest.slice(start + HIGHLIGHT_START.length);
    const end = afterStart.indexOf(HIGHLIGHT_END);
    if (end < 0) {
      parts.push(<Fragment key={key++}>{afterStart}</Fragment>);
      break;
    }
    parts.push(<mark key={key++}>{afterStart.slice(0, end)}</mark>);
    rest = afterStart.slice(end + HIGHLIGHT_END.length);
  }
  return <>{parts}</>;
}

function AcademicText({ value }: { value: string }) {
  const parts: ReactNode[] = [];
  const mathPattern =
    /\$\$([\s\S]+?)\$\$|\$(?!\s*\d[\d,.]*(?:[KMBT])?(?:\s+(?:[A-Za-z(])|(?=[,.;:)](?:\s|$))))([^$\n]+?)\$|\\\(([\s\S]+?)\\\)/gi;
  let cursor = 0;
  let key = 0;
  for (const match of value.matchAll(mathPattern)) {
    const start = match.index ?? 0;
    if (start > cursor) {
      parts.push(
        <HighlightedText
          key={key++}
          value={value.slice(cursor, start)}
        />,
      );
    }
    const rawMath = match[1] ?? match[2] ?? match[3] ?? "";
    const math = rawMath
      .replaceAll(HIGHLIGHT_START, "")
      .replaceAll(HIGHLIGHT_END, "");
    const highlighted =
      rawMath.includes(HIGHLIGHT_START) ||
      rawMath.includes(HIGHLIGHT_END);
    const formula = (
      <InlineMath
        source={math}
        displayMode={match[1] !== undefined}
      />
    );
    parts.push(
      highlighted ? (
        <mark className="math-highlight" key={key++}>
          {formula}
        </mark>
      ) : (
        <Fragment key={key++}>{formula}</Fragment>
      ),
    );
    cursor = start + match[0].length;
  }
  if (cursor < value.length) {
    parts.push(
      <HighlightedText key={key++} value={value.slice(cursor)} />,
    );
  }
  return <>{parts}</>;
}

function InlineMath({
  source,
  displayMode,
}: {
  source: string;
  displayMode: boolean;
}) {
  const rendered = useMemo(
    () =>
      katex.renderToString(source, {
        displayMode,
        throwOnError: false,
        strict: "ignore",
        trust: false,
        output: "htmlAndMathml",
      }),
    [displayMode, source],
  );
  return (
    <span
      className="academic-math"
      dangerouslySetInnerHTML={{ __html: rendered }}
    />
  );
}

function Pagination({
  page,
  totalPages,
  onChange,
}: {
  page: number;
  totalPages: number;
  onChange: (page: number) => void;
}) {
  if (totalPages <= 1) return null;
  return (
    <nav className="pagination" aria-label="结果分页">
      <button
        type="button"
        disabled={page <= 1}
        onClick={() => onChange(page - 1)}
      >
        <ArrowLeft size={17} aria-hidden="true" />
        上一页
      </button>
      <span>
        第 <strong>{page}</strong> / {totalPages} 页
      </span>
      <button
        type="button"
        disabled={page >= totalPages}
        onClick={() => onChange(page + 1)}
      >
        下一页
        <ArrowRight size={17} aria-hidden="true" />
      </button>
    </nav>
  );
}

function LoadingState() {
  return (
    <div className="loading-list" aria-label="正在加载论文">
      {[0, 1, 2].map((item) => (
        <div className="paper-skeleton" key={item}>
          <span />
          <strong />
          <i />
          <p />
          <p />
        </div>
      ))}
    </div>
  );
}

function EmptyState({
  mode,
  hasQuery,
  onReset,
}: {
  mode: SearchMode;
  hasQuery: boolean;
  onReset: () => void;
}) {
  const awaitingAuthor = mode === "author" && !hasQuery;
  return (
    <div className="state-card">
      {mode === "author" ? (
        <UserRound size={28} aria-hidden="true" />
      ) : (
        <Search size={28} aria-hidden="true" />
      )}
      <h3>
        {awaitingAuthor ? "输入作者名称开始检索" : "没有找到匹配的论文"}
      </h3>
      <p>
        {awaitingAuthor
          ? "一次输入一位作者，例如 Tong Sun；添加 0006 可限定到该 DBLP 身份。"
          : mode === "author"
            ? "请检查姓名或四位编号，也可以切换年份或会议范围。"
            : "可以尝试减少关键词、切换年份，或取消部分会议筛选。"}
      </p>
      <button className="secondary-button" type="button" onClick={onReset}>
        <RotateCcw size={16} aria-hidden="true" />
        清除全部条件
      </button>
    </div>
  );
}

function ErrorState({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  return (
    <div className="state-card error-state" role="alert">
      <X size={28} aria-hidden="true" />
      <h3>暂时无法读取论文库</h3>
      <p>{message}</p>
      <button className="secondary-button" type="button" onClick={onRetry}>
        重新加载
      </button>
    </div>
  );
}

function shortenAbstract(
  value: string | null,
  limit = 420,
): string | null {
  if (!value || value.length <= limit) return value;
  const boundary = value.lastIndexOf(" ", limit);
  let end = boundary > limit * 0.75 ? boundary : limit;
  const prefix = value.slice(0, end);
  const dollarCount = Array.from(prefix.matchAll(/(?<!\\)\$/g)).length;
  if (dollarCount % 2 === 1) {
    const opening = prefix.lastIndexOf("$");
    const closing = value.indexOf("$", end);
    end =
      closing >= 0 && closing - end <= 80
        ? closing + 1
        : opening;
  }
  return `${value.slice(0, end).trimEnd()}…`;
}

function formatNumber(value: number) {
  return new Intl.NumberFormat("zh-CN").format(value);
}

function yearPreferenceLabel(value: number) {
  if (value < 0.5) return "偏旧";
  if (value > 0.5) return "偏新";
  return "均衡";
}

function formatDateTime(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function formatDigestDate(value: string) {
  const [, month, day] = value.split("-");
  if (!month || !day) return value;
  return `${Number(month)} 月 ${Number(day)} 日`;
}

function jobLabel(value: string) {
  return (
    {
      metadata_sync: "新论文检查",
      abstract_retry: "摘要重试",
      affiliation_sync: "机构补全",
    }[value] || value
  );
}

function jobStatusLabel(status: JobRunStatus) {
  return {
    running: "进行中",
    completed: "成功",
    partial: "部分成功",
    failed: "失败",
  }[status];
}

async function readApiError(response: Response): Promise<string> {
  try {
    const value = (await response.json()) as { detail?: string };
    return value.detail || `请求失败（${response.status}）`;
  } catch {
    return `请求失败（${response.status}）`;
  }
}

export default App;

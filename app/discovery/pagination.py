import math
import re
from typing import Optional
from urllib.parse import urlparse, parse_qs


PAGINATION_PARAMETERS = [
    "page",
    "pagenum",
    "paged",
    "p",
    "pageNumber",
    "pageIndex",
    "page_no",
    "pg",
    "offset",
    "start",
]

PATH_KEYWORD_REGEX = re.compile(
    r"(.*?/(?:page|p|pg|pagination)[/-])(\d+)(/?.*)",
    re.IGNORECASE
)


def detect_pagination(
    url: str,
    links: list[str],
    html: Optional[str] = None,
) -> dict:

    signals = []

    # Check the current URL
    parsed = urlparse(url)
    base_host = parsed.netloc.lower()
    curr_path = parsed.path.rstrip("/")

    query_params = parse_qs(
        parsed.query
    )

    for parameter in PAGINATION_PARAMETERS:
        if parameter in query_params:
            vals = query_params[parameter]
            if any(v.isdigit() for v in vals):
                sig = {
                    "type": "query_parameter",
                    "parameter": parameter
                }
                if parameter == "offset":
                    sig["step"] = 50
                signals.append(sig)

    # Path-based pagination tracking
    path_pagination_groups: dict[str, list[tuple[int, str]]] = {}

    # Check if the current URL itself already has path pagination
    m_curr = PATH_KEYWORD_REGEX.search(parsed.path)
    if m_curr:
        prefix, num_str, suffix = m_curr.group(1), m_curr.group(2), m_curr.group(3)
        pattern = f"{prefix}{{page}}{suffix}"
        path_pagination_groups[pattern] = [(int(num_str), url)]

    # Check links on the page (only same-host or relative links)
    for link in links:
        parsed_link = urlparse(link)
        link_host = parsed_link.netloc.lower()

        # Skip links belonging to external domains (e.g. tracking links, search engines, sponsors)
        if link_host and base_host and link_host != base_host:
            continue

        link_query_params = parse_qs(
            parsed_link.query
        )

        for parameter in PAGINATION_PARAMETERS:
            if parameter in link_query_params:
                vals = link_query_params[parameter]
                # Pagination parameter value must be numeric
                if any(v.isdigit() for v in vals):
                    additional_query_params = {
                        key: values[0]
                        for key, values in link_query_params.items()
                        if key != parameter and values
                    }
                    signal = {
                        "type": "link_parameter",
                        "parameter": parameter,
                        "url": link
                    }
                    if additional_query_params:
                        signal["additional_query_params"] = additional_query_params
                    signals.append(signal)

        # Check path-based pagination
        link_path = parsed_link.path
        m = PATH_KEYWORD_REGEX.search(link_path)
        if m:
            prefix, num_str, suffix = m.group(1), m.group(2), m.group(3)
            pattern = f"{prefix}{{page}}{suffix}"
            page_num = int(num_str)
            if pattern not in path_pagination_groups:
                path_pagination_groups[pattern] = []
            path_pagination_groups[pattern].append((page_num, link))
        elif curr_path and curr_path != "/":
            m2 = re.match(re.escape(curr_path) + r"/(\d+)(/?.*)", link_path)
            if m2:
                num_str, suffix = m2.group(1), m2.group(2)
                pattern = f"{curr_path}/{{page}}{suffix}"
                page_num = int(num_str)
                if pattern not in path_pagination_groups:
                    path_pagination_groups[pattern] = []
                path_pagination_groups[pattern].append((page_num, link))

    # Check embedded JavaScript / HTML pagination configurations (e.g. A2Z Events, jsPaginator, ajaxParams)
    if html:
        limit_val = None
        offset_val = None
        m_ajax = re.search(r"ajaxParams\s*=\s*\{([^}]+)\}", html, re.DOTALL)
        if m_ajax:
            block = m_ajax.group(1)
            m_lim = re.search(r"['\"]limit['\"]\s*:\s*['\"]?(\d+)['\"]?", block)
            if m_lim:
                limit_val = int(m_lim.group(1))
            m_off = re.search(r"['\"]offset['\"]\s*:\s*['\"]?(\d+)['\"]?", block)
            if m_off:
                offset_val = int(m_off.group(1))

        # Check total count from jsPaginator call or total count indicators
        total_count = None
        m_pag = re.search(r"jsPaginator\s*\([^;]+?,\s*(\d+)\s*\)", html)
        if m_pag:
            total_count = int(m_pag.group(1))
        else:
            m_tot = re.search(r"['\"]?(?:total(?:_items|_count|Count|Records)?|count)['\"]?\s*[:=]\s*['\"]?(\d+)['\"]?", html)
            if m_tot:
                val = int(m_tot.group(1))
                if val > 50:
                    total_count = val

        if limit_val or offset_val:
            step = limit_val or offset_val or 50
            total_pages = math.ceil(total_count / step) if total_count and step else None
            existing_offset = next((s for s in signals if s.get("parameter") == "offset"), None)
            if existing_offset:
                existing_offset["step"] = step
                if total_pages:
                    existing_offset["total_pages"] = total_pages
                if total_count:
                    existing_offset["total_count"] = total_count
            else:
                signals.append({
                    "type": "query_parameter",
                    "parameter": "offset",
                    "step": step,
                    "total_count": total_count,
                    "total_pages": total_pages,
                })

        # JetEngine exposes directory pagination in its embedded listing props,
        # even when the pagination links are generated only after JavaScript runs.
        max_pages_match = re.search(
            r'["\']?max_num_pages["\']?\s*:\s*["\']?(\d+)',
            html,
            re.IGNORECASE,
        )
        if max_pages_match:
            total_pages = int(max_pages_match.group(1))
            found_posts_match = re.search(
                r'["\']?found_posts["\']?\s*:\s*["\']?(\d+)',
                html,
                re.IGNORECASE,
            )
            total_count = int(found_posts_match.group(1)) if found_posts_match else None
            parameter = "pagenum" if re.search(r"\bpagenum\b", html, re.IGNORECASE) else "page"
            existing = next(
                (signal for signal in signals if signal.get("parameter") == parameter),
                None,
            )
            if existing:
                existing["total_pages"] = total_pages
                if total_count is not None:
                    existing["total_count"] = total_count
            else:
                signal = {
                    "type": "query_parameter",
                    "parameter": parameter,
                    "total_pages": total_pages,
                    "total_count": total_count,
                }
                valid_params_match = re.search(
                    r'valid_url_params["\']?\s*:\s*\[([^\]]*)\]',
                    html,
                    re.IGNORECASE,
                )
                if (
                    parameter == "pagenum"
                    and valid_params_match
                    and re.search(r'["\']jsf["\']', valid_params_match.group(1))
                    and re.search(r'["\']jet-engine["\']\s*:\s*\{', html, re.IGNORECASE)
                ):
                    signal["additional_query_params"] = {"jsf": "jet-engine"}
                signals.append(signal)

    param_max_pages: dict[str, int] = {}
    param_values: dict[str, list[int]] = {}
    for sig in signals:
        if sig.get("type") == "link_parameter":
            param = sig.get("parameter")
            link_url = sig.get("url", "")
            q = parse_qs(urlparse(link_url).query)
            if param and param in q:
                for v in q[param]:
                    if v.isdigit():
                        num = int(v)
                        param_max_pages[param] = max(param_max_pages.get(param, 0), num)
                        param_values.setdefault(param, []).append(num)

    param_steps: dict[str, int] = {}
    for param, vals in param_values.items():
        uniq = sorted(set(vals))
        if len(uniq) >= 2:
            diffs = [uniq[i + 1] - uniq[i] for i in range(len(uniq) - 1) if uniq[i + 1] > uniq[i]]
            if diffs:
                min_diff = min(diffs)
                if min_diff > 1 and (param in ("start", "offset") or uniq[0] == 0):
                    param_steps[param] = min_diff

    for sig in signals:
        if sig.get("type") == "link_parameter":
            param = sig.get("parameter")
            step_val = param_steps.get(param)
            if step_val and step_val > 1:
                sig["step"] = step_val
                max_val = param_max_pages.get(param, 0)
                if max_val > 0:
                    total_p = (max_val // step_val) + (1 if 0 in param_values.get(param, []) else 0)
                    sig["max_page"] = total_p
                    sig["total_pages"] = total_p
            elif param in param_max_pages and param_max_pages[param] > 1:
                sig["max_page"] = param_max_pages[param]
                sig["total_pages"] = param_max_pages[param]

    for pattern, items in path_pagination_groups.items():
        page_nums = [item[0] for item in items]
        max_page = max(page_nums) if page_nums else None
        sample_url = items[0][1] if items else None
        signals.append({
            "type": "path_parameter",
            "parameter": f"path:{pattern}",
            "path_pattern": pattern,
            "max_page": max_page,
            "total_pages": max_page,
            "url": sample_url,
        })

    # Fallback 1: explicit rel="next" in HTML when no numeric/path signals found
    if not signals and html:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin
        soup = BeautifulSoup(html, "html.parser")
        rel_next_tag = soup.find(["a", "link"], rel=lambda r: r and ("next" in r if isinstance(r, list) else "next" in str(r).lower().split()))
        if rel_next_tag and rel_next_tag.get("href"):
            next_href = urljoin(url, str(rel_next_tag["href"]).strip())
            nh_host = urlparse(next_href).netloc.lower()
            if (not nh_host or not base_host or nh_host == base_host) and next_href != url:
                signals.append({
                    "type": "rel_next",
                    "parameter": "__rel_next__",
                    "next_url": next_href,
                })

    # Fallback 2: alphabetical A-Z query-parameter pagination on same-host directory links
    if not signals and links:
        alpha_groups: dict[str, list[str]] = {}
        alpha_extra: dict[str, dict[str, str]] = {}
        for link in links:
            p_link = urlparse(link)
            l_host = p_link.netloc.lower()
            if l_host and base_host and l_host != base_host:
                continue
            l_qs = parse_qs(p_link.query)
            for param in ("letter", "alpha", "char", "initial", "starts_with"):
                if param in l_qs and l_qs[param]:
                    val = l_qs[param][0].strip()
                    if len(val) == 1 and val.isalpha():
                        alpha_groups.setdefault(param, [])
                        if val.upper() not in alpha_groups[param]:
                            alpha_groups[param].append(val.upper())
                        alpha_extra.setdefault(
                            param,
                            {k: vs[0] for k, vs in l_qs.items() if k != param and vs},
                        )
        for param, letters in alpha_groups.items():
            if len(letters) >= 3:
                signals.append({
                    "type": "alphabetical",
                    "parameter": param,
                    "letters": letters,
                    "total_pages": len(letters),
                    "additional_query_params": alpha_extra.get(param, {}),
                })
                break

    return {
        "has_pagination": len(signals) > 0,
        "signals": signals
    }

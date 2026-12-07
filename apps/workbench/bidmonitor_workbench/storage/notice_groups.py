"""Page matching notices by original title without changing their identity or entitlements."""
import sqlite3


def notice_group_page(db: sqlite3.Connection, base, where, args, *, member_of, limit, offset, split_access):
    # Inline the filtered set: the outer scan uses publication order and each
    # sibling lookup uses the existing (search_visible, title, id) index.
    eligible = ("WITH eligible AS NOT MATERIALIZED (SELECT p.id,p.title,p.region,p.source,"
                "p.notice_type,p.published_at,p.created_at" + base + where + ") ")
    groupable = ("a.title<>'' AND publication_day(a.published_at)<>'' "
                 "AND (a.region<>'' OR a.source<>'')")
    siblings = ("b.title=a.title AND b.region=a.region AND b.notice_type=a.notice_type "
                "AND (a.region<>'' OR b.source=a.source) "
                "AND publication_day(b.published_at)=publication_day(a.published_at)")
    if split_access:
        siblings += " AND source_allowed(b.id)=source_allowed(a.id)"
    order_a = "a.published_at DESC,a.created_at DESC,a.id"
    order_b = "b.published_at DESC,b.created_at DESC,b.id"
    if member_of:
        # Both the anchor and each child must satisfy the same search and permissions.
        members = (" FROM eligible a CROSS JOIN eligible b WHERE a.id=? AND b.title=a.title "
                   "AND (b.id=a.id OR (" + groupable + " AND " + siblings + "))")
        params = (*args, member_of)
        total = db.execute(eligible + "SELECT count(*)" + members, params).fetchone()[0]
        rows = db.execute(eligible + "SELECT b.id" + members + " ORDER BY " + order_b +
                          " LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
        return {row[0]: 1 for row in rows}, total, offset + len(rows) < total

    peers = " FROM eligible b WHERE " + siblings
    representative = "(SELECT b.id" + peers + " ORDER BY " + order_b + " LIMIT 1)"
    count = "CASE WHEN " + groupable + " THEN (SELECT count(*)" + peers + ") ELSE 1 END"
    query = (eligible + "SELECT a.id," + count + " FROM eligible a WHERE NOT (" + groupable +
             ") OR a.id=" + representative + " ORDER BY " + order_a + " LIMIT ? OFFSET ?")
    # total counts individual records. Fetching one extra group makes next-page
    # navigation accurate without grouping the entire collection for every page.
    total = db.execute("SELECT count(*)" + base + where, args).fetchone()[0]
    rows = db.execute(query, (*args, limit + 1, offset)).fetchall()
    return {row[0]: row[1] for row in rows[:limit]}, total, len(rows) > limit

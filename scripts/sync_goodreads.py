#!/usr/bin/env python3
"""Publish the read shelf from a Goodreads export as books.json in a gist."""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
from datetime import date
from http.client import HTTPException, HTTPSConnection
from time import sleep
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


DEFAULT_GIST_ID = "0d43ed45e70dd749da132a4a301c648f"
GIST_FILENAME = "books.json"
REQUIRED_COLUMNS = {"Book Id", "Title", "Author", "My Rating", "Date Read", "Exclusive Shelf"}
COVERS_API = "https://covers.openlibrary.org/b"
SEARCH_API = "https://openlibrary.org/search.json"


def read_books(path):
    books = {}
    isbns = {}
    with open(path, encoding="utf-8-sig", newline="") as export:
        rows = csv.DictReader(export, strict=True)
        missing = REQUIRED_COLUMNS.difference(rows.fieldnames or ())
        if missing:
            raise ValueError(f"missing Goodreads columns: {', '.join(sorted(missing))}")

        for row in rows:
            if None in row or None in row.values():
                raise ValueError(f"malformed CSV record ending on line {rows.line_num}")
            if row["Exclusive Shelf"].strip() != "read":
                continue

            book_id = row["Book Id"].strip()
            title = row["Title"].strip()
            if not re.fullmatch(r"[0-9]+", book_id) or not title:
                raise ValueError(f"missing title or invalid book ID on line {rows.line_num}")

            try:
                rating = float(row["My Rating"].strip() or "0")
                if rating not in range(6):
                    raise ValueError
                date_read = row["Date Read"].strip().replace("/", "-")
                date_read = date.fromisoformat(date_read).isoformat() if date_read else None
            except ValueError:
                raise ValueError(f"invalid rating or date read on line {rows.line_num}") from None

            book = {
                "bookId": book_id,
                "title": title,
                "author": row["Author"].strip(),
                "rating": int(rating) if rating else None,
                "dateRead": date_read,
                "coverUrl": None,
            }
            previous = books.get(book_id)
            if previous is None or (date_read or "") > (previous["dateRead"] or ""):
                books[book_id] = book
                isbns[book_id] = export_isbn(row)

    return sorted(books.values(), key=lambda book: book["dateRead"] or "", reverse=True), isbns


def export_isbn(row):
    for column, pattern in (("ISBN13", r"[0-9]{13}"), ("ISBN", r"[0-9]{9}[0-9X]")):
        isbn = row.get(column, "").strip().strip('="').upper()
        if re.fullmatch(pattern, isbn):
            return isbn
    return None


def open_library_json(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "blog-backend/0.1"})
    try:
        with urlopen(request, timeout=8) as response:
            data = json.load(response)
            return data if isinstance(data, dict) else {}
    except (OSError, HTTPException, ValueError):
        return {}


def cover_url(cover_id):
    if type(cover_id) is int and cover_id > 0:
        return f"{COVERS_API}/id/{cover_id}-L.jpg?default=false"
    return None


def catalog_key(text):
    return "".join(char for char in text.casefold() if char.isalnum())


def fetch_cover(book, isbn):
    if isbn:
        cover = cover_url(open_library_json(f"{COVERS_API}/isbn/{isbn}.json").get("id"))
        if cover:
            return cover

    author = book["author"]
    if not author:
        return None

    # Goodreads appends series names and volume numbers to some titles.
    title = re.sub(r"\s+\([^()]*#\d[^()]*\)$", "", book["title"])
    query = urlencode({
        "title": title,
        "author": author,
        "fields": "title,author_name,cover_i",
        "limit": 8,
    })
    # Open Library's Search API allows one request per second by default.
    sleep(1)
    results = open_library_json(f"{SEARCH_API}?{query}")
    for match in results.get("docs", []):
        if catalog_key(match.get("title", "")) != catalog_key(title):
            continue
        if not any(catalog_key(name) == catalog_key(author) for name in match.get("author_name", [])):
            continue
        cover = cover_url(match.get("cover_i"))
        if cover:
            return cover
    return None


def read_gist_books(gist_id):
    result = subprocess.run(
        ["gh", "api", f"gists/{gist_id}", "--hostname", "github.com"],
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=True,
    )
    gist_file = json.loads(result.stdout)["files"].get(GIST_FILENAME)
    if gist_file is None:
        return None
    if gist_file.get("truncated"):
        raise ValueError(f"GitHub returned an incomplete {GIST_FILENAME}")

    books = json.loads(gist_file["content"])
    if not isinstance(books, list) or any(not isinstance(book, dict) for book in books):
        raise ValueError(f"expected an array of books in {GIST_FILENAME}")
    return books


def request_blog_deployment(hook):
    url = urlsplit(hook)
    if url.scheme != "https" or not url.hostname:
        raise ValueError("expected an HTTPS deploy hook URL")

    path = url.path or "/"
    if url.query:
        path += f"?{url.query}"
    connection = HTTPSConnection(url.hostname, url.port, timeout=15)
    try:
        connection.request("POST", path)
        with connection.getresponse() as response:
            return response.status
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", nargs="?", default="goodreads_library_export.csv")
    parser.add_argument("--gist-id", default=os.environ.get("GIST_ID") or DEFAULT_GIST_ID)
    parser.add_argument("--dry-run", action="store_true", help="print JSON without updating GitHub")
    parser.add_argument("--skip-covers", action="store_true", help="skip Open Library cover lookups")
    args = parser.parse_args()
    offline = args.dry_run and args.skip_covers
    if not offline and not re.fullmatch(r"[0-9a-fA-F]+", args.gist_id):
        parser.error("--gist-id must be a GitHub gist ID")

    try:
        books, isbns = read_books(args.csv)
        existing_books = None if offline else read_gist_books(args.gist_id)
        saved_covers = {
            book["bookId"]: book["coverUrl"]
            for book in existing_books or []
            if isinstance(book.get("bookId"), str) and isinstance(book.get("coverUrl"), str)
        }
        for book in books:
            book["coverUrl"] = saved_covers.get(book["bookId"]) or None

        missing_covers = [book for book in books if book["coverUrl"] is None]
        looked_up_covers = bool(missing_covers) and not args.skip_covers
        if looked_up_covers:
            for book in missing_covers:
                book["coverUrl"] = fetch_cover(book, isbns[book["bookId"]])
        if not offline:
            reused = len(books) - len(missing_covers)
            found = sum(book["coverUrl"] is not None for book in missing_covers)
            missing = len(missing_covers) - found
            print(f"Covers: {reused} reused, {found} found, {missing} unavailable.", file=sys.stderr)

        content = json.dumps(books, ensure_ascii=False, indent=2) + "\n"
        if args.dry_run:
            sys.stdout.write(content)
            return
        if books == existing_books:
            print(f"{GIST_FILENAME} is already up to date in gist {args.gist_id}.")
            return
        if looked_up_covers and read_gist_books(args.gist_id) != existing_books:
            raise ValueError(f"{GIST_FILENAME} changed during cover lookup; rerun the sync")

        payload = json.dumps({"files": {GIST_FILENAME: {"content": content}}})
        subprocess.run(
            [
                "gh", "api", f"gists/{args.gist_id}", "--hostname", "github.com",
                "--method", "PATCH", "--input", "-", "--silent",
            ],
            input=payload,
            text=True,
            check=True,
        )
    except (OSError, ValueError, csv.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Goodreads sync failed: {error}\n")

    print(f"Published {len(books)} books to {GIST_FILENAME} in gist {args.gist_id}.")
    hook = os.environ.get("CLOUDFLARE_DEPLOY_HOOK", "").strip()
    if not hook:
        return
    try:
        status = request_blog_deployment(hook)
    except (OSError, HTTPException, ValueError):
        parser.exit(1, "The gist was updated, but the deploy hook could not be called. Check Cloudflare before retrying.\n")
    if not 200 <= status < 300:
        parser.exit(1, f"The gist was updated, but the deploy hook returned HTTP {status}. Retry the deployment from Cloudflare.\n")
    print("Cloudflare deployment requested.")


if __name__ == "__main__":
    main()

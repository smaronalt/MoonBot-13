    to_send = final[:MAX_ALERTS_PER_RUN]  # the rest stay unseen and go out next run
    for s in to_send:
        finalize_shipping(s)

    print(f"queries={len(queries)} failed={failures} matches={len(candidates)} "
          f"passed_filters={len(final)} sending={len(to_send)}")
    for s in to_send:
        print(f"  {s['trust']:3d}  [{s.get('ship_status', 'unverified')}]  {s['url']}  "
              f"| price={s.get('price')} {s.get('currency') or ''} "
              f"ship={s.get('ship_cost')} ({s.get('ship_source')}) | {'; '.join(s['reasons'])}")

    if to_send and not DRY_RUN:
        if not WEBHOOK:
            print("DISCORD_WEBHOOK_URL not set", file=sys.stderr)
            return 1
        try:
            send_alerts(to_send)
        except Exception as e:
            notify_admin(f"⚠️ Moon 13 bot: Discord send failed: {e}")
            print(f"[error] Discord send failed: {e}", file=sys.stderr)
            return 1
        for s in to_send:
            state["seen"][s["key"]] = now.isoformat()
            if s.get("price") and s.get("currency") and s.get("ptype"):
                hist = state["prices"].setdefault(f"{s['currency']}:{s['ptype']}", [])
                hist.append(s["price"])
                del hist[:-50]
    if not DRY_RUN:
        save_state(state)
    return 0


def send_test():
    item = {
        "url": "https://example.com/this-is-a-test", "title": "TEST - Kayou MLP Moon 13 booster box",
        "desc": "This is a test message from the bot setup. Nothing to buy here.",
        "trust": 82, "price": 0, "currency": "USD", "how": "English name",
        "reasons": ["test message (+0)"],
    }
    item["price"] = None
    post_discord(WEBHOOK, {"username": "Moon 13 Finder", "content": "🧪 Test message", "embeds": [build_embed(item)]})
    print("test sent")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_test()
        sys.exit(0)
    sys.exit(run())

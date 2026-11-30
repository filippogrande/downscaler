    message = (
        f"✅ Incidente risolto - {duration_min:.0f} minuti\n"
        f"Servizi fermati: {len(fermati)} ({', '.join(fermati)})\n"
        f"Log: {snapshot_dir}"
    )
    notify(message, config)

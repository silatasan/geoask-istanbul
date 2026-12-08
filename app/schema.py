"""LLM'e verilecek şema açıklamasını canlı veritabanından üretir."""

TABLE_NOTES = {
    "ilceler": "İstanbul'un 39 ilçesi. nufus = mahalle nüfuslarının toplamı (TÜİK ADNKS 2025).",
    "mahalleler": "Mahalle sınırları. ilce_id → ilceler.id. nufus TÜİK ADNKS 2025; mahalle olmayan birkaç obje "
                  "(muhtarlık binası, OSB) ve veri yüklenmediyse NULL.",
    "poi": "İlgi noktaları (OSM). Nokta veya alan geometrisi olabilir (ör. parklar, okul bahçeleri). "
           "mahalle_id → mahalleler.id, ilce_id → ilceler.id.",
    "yerler": "İlçe veya mahalle olmayan yer adları (OSM place noktaları: semt, meydan, mevki), ör. Moda, Taksim. "
              "Tek nokta geometrisi; ilce/mahalle mekânsal olarak atanmıştır.",
}


def build_schema_text(con) -> str:
    lines = []
    for table, note in TABLE_NOTES.items():
        cols = con.execute(f"DESCRIBE {table}").fetchall()
        col_txt = ", ".join(f"{c[0]} {c[1]}" for c in cols)
        lines.append(f"TABLE {table} -- {note}\n  columns: {col_txt}")

    cats = con.execute(
        "SELECT kategori, count(*) FROM poi GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()
    lines.append(
        "poi.kategori values (count): " + ", ".join(f"{k} ({n})" for k, n in cats)
    )

    turler = con.execute("SELECT tur, count(*) FROM yerler GROUP BY 1 ORDER BY 2 DESC").fetchall()
    lines.append("yerler.tur values (count): " + ", ".join(f"{k} ({n})" for k, n in turler))

    ilceler = [r[0] for r in con.execute("SELECT ad FROM ilceler ORDER BY ad").fetchall()]
    lines.append("İlçe names: " + ", ".join(ilceler))

    with_pop, total = con.execute("SELECT count(nufus), count(*) FROM mahalleler").fetchone()
    if with_pop:
        lines.append(f"Population data loaded: yes (TÜİK ADNKS 2025, {with_pop}/{total} mahalleler rows have nufus)")
    else:
        lines.append("Population data loaded: no (nufus is NULL; per-person questions cannot be answered)")
    return "\n\n".join(lines)

"""LLM'e verilecek şema açıklamasını canlı veritabanından üretir."""

TABLE_NOTES = {
    "ilceler": "İstanbul'un 39 ilçesi. nufus = mahalle nüfuslarının toplamı (TÜİK ADNKS 2025).",
    "mahalleler": "Mahalle sınırları. ilce_id → ilceler.id. nufus TÜİK ADNKS 2025 (veri yüklenmediyse NULL).",
    "poi": "İlgi noktaları (OSM). Nokta veya alan geometrisi olabilir (ör. parklar, okul bahçeleri). "
           "mahalle_id → mahalleler.id, ilce_id → ilceler.id.",
    "yerler": "İlçe veya mahalle olmayan yer adları (OSM place noktaları: semt, meydan, mevki), ör. Moda, Taksim. "
              "Tek nokta geometrisi; ilce/mahalle mekânsal olarak atanmıştır.",
    "mahalle_karnesi": "Mahalle karnesi (erişim göstergeleri), mahalle başına bir satır; mahalle_id → mahalleler.id, "
                       "geom = mahalle poligonu (EPSG:4326). *_m: mahallenin içine 150 m aralıkla serpilen "
                       "noktalardan en yakın hastane / raylı ulaşım / eczane / okul / parka kuş uçuşu uzaklığın "
                       "ortalaması (metre); *_m_maks: en uzak noktanınki; nokta_sayisi: nokta sayısı.*_sayisi: mahalledeki sayı. *_10b: 10 bin "
                       "kişiye düşen sayı, küçük nüfus için ilçe oranına doğru düzeltilmiş (skor bunu kullanır); "
                       "*_ham_10b: düzeltilmemiş oran. "
                       "p_*: o metriğin İstanbul geneli yüzdeliği (0–100, yüksek = iyi). erisim_skoru: p_* ağırlıklı "
                       "ortalaması (0–100). istanbul_sira (1 = en iyi, istanbul_toplam içinde), ilce_sira / ilce_toplam.",
}


def build_schema_text(con) -> str:
    lines = []
    existing = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    for table, note in TABLE_NOTES.items():
        if table not in existing:  # ör. nüfus yüklenmediyse mahalle_karnesi yok
            continue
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

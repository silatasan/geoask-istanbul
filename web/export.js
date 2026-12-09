/* Sonuçları dışa aktarma: GeoJSON ve CSV tarayıcıda üretilir (sunucuya gitmez).
   DOM'a dokunmayan saf fonksiyonlar; tests/js/export_test.html bunları headless tarayıcıda test eder. */
(function (root) {
  "use strict";

  const TR_ASCII = { ç: "c", ğ: "g", ı: "i", ö: "o", ş: "s", ü: "u", â: "a", î: "i", û: "u" };

  // "Kadıköy'deki eczaneler" → "kadikoy-eczaneler": Türkçe harfler ASCII karşılığına çevrilir, kesmeden sonraki
  // ek atılır, harf/rakam dışı her şey tek tireye iner.
  function slugify(text, maxLen = 60) {
    let s = String(text || "").toLocaleLowerCase("tr");
    s = s.replace(/['’‘`]\p{L}+/gu, "");
    s = s.replace(/[çğıöşüâîû]/g, (c) => TR_ASCII[c]);
    s = s.normalize("NFKD").replace(/[̀-ͯ]/g, "");
    s = s.replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
    if (s.length > maxLen) s = s.slice(0, maxLen).replace(/-[^-]*$/, "") || s.slice(0, maxLen);
    return s;
  }

  function isoDate(d) {
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }

  // Dosya adı kökü: deger_etiketi, yoksa baslik, yoksa soru; sonuna yerel tarih.
  function fileStem(data, date = new Date()) {
    const d = data || {};
    const base = slugify(d.deger_etiketi) || slugify(d.baslik) || slugify(d.soru) || "geoask-sonuc";
    return `${base}-${isoDate(date)}`;
  }

  function toGeoJSON(fc) {
    return JSON.stringify(fc || { type: "FeatureCollection", features: [] });
  }

  /* ---- WKT ---- */
  const num = (n) => String(n);
  const pt = (c) => `${num(c[0])} ${num(c[1])}`;
  const line = (cs) => `(${cs.map(pt).join(", ")})`;
  const poly = (rings) => `(${rings.map(line).join(", ")})`;

  function toWKT(g) {
    if (!g) return "";
    const c = g.coordinates;
    switch (g.type) {
      case "Point": return `POINT (${pt(c)})`;
      case "MultiPoint": return `MULTIPOINT (${c.map((p) => `(${pt(p)})`).join(", ")})`;
      case "LineString": return `LINESTRING ${line(c)}`;
      case "MultiLineString": return `MULTILINESTRING (${c.map(line).join(", ")})`;
      case "Polygon": return `POLYGON ${poly(c)}`;
      case "MultiPolygon": return `MULTIPOLYGON (${c.map(poly).join(", ")})`;
      case "GeometryCollection": return `GEOMETRYCOLLECTION (${g.geometries.map(toWKT).join(", ")})`;
      default: return "";
    }
  }

  /* ---- CSV (Türkçe Excel: UTF-8 BOM, ";" ayraç, ondalık virgül) ---- */
  function cell(v) {
    if (v === null || v === undefined) return "";
    if (typeof v === "number") return Number.isFinite(v) ? String(v).replace(".", ",") : "";
    let s = typeof v === "object" ? JSON.stringify(v) : String(v);
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;  // Excel formül enjeksiyonu
    return /[;"\r\n]|^\s|\s$/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  }

  // res: /api/ask "sonuc" nesnesi. Satırlar geojson'dan (satır limitine kadar hepsi), geometri yoksa rows'tan.
  // Nokta sonuçlarda lon/lat, diğer geometrilerde wkt kolonu eklenir (karışıksa ikisi de).
  function toCSV(res) {
    const cols = (res && res.columns) || [];
    const feats = (res && res.geojson && res.geojson.features) || [];
    const rows = feats.length ? feats.map((f) => ({ p: f.properties || {}, g: f.geometry }))
      : ((res && res.rows) || []).map((r) => ({ p: r, g: null }));
    const isPoint = (g) => g && g.type === "Point";
    const hasPoint = rows.some((r) => isPoint(r.g));
    const hasOther = rows.some((r) => r.g && !isPoint(r.g));

    const header = [...cols];
    if (hasPoint) header.push("lon", "lat");
    if (hasOther) header.push("wkt");
    const lines = [header.map(cell).join(";")];
    for (const r of rows) {
      const out = cols.map((c) => cell(r.p[c]));
      if (hasPoint) out.push(...(isPoint(r.g) ? [cell(r.g.coordinates[0]), cell(r.g.coordinates[1])] : ["", ""]));
      if (hasOther) out.push(r.g && !isPoint(r.g) ? cell(toWKT(r.g)) : "");
      lines.push(out.join(";"));
    }
    return "﻿" + lines.join("\r\n") + "\r\n";
  }

  /* ---- Koordinat sistemleri (Shapefile / GeoPackage / CSV) ---- */
  // GeoJSON (RFC 7946) yalnızca WGS84'e izin verir; projeksiyonlu dosyalar sunucuda pyproj ile üretilir.
  const CRS_LIST = [
    { code: "EPSG:4326", ek: "wgs84", ad: "WGS84 (EPSG:4326)" },
    { code: "EPSG:32635", ek: "utm35n", ad: "UTM 35N (EPSG:32635)" },
    { code: "EPSG:5254", ek: "tm30", ad: "TUREF / TM30 (EPSG:5254)" },
    { code: "EPSG:5253", ek: "tm27", ad: "TUREF / TM27 (EPSG:5253)" },
  ];
  const TM_SINIR = 28.5;   // TM27: 25,5°–28,5°D, TM30: 28,5°–31,5°D
  const TM = { "EPSG:5253": { ad: "TM27", min: 25.5, max: TM_SINIR }, "EPSG:5254": { ad: "TM30", min: TM_SINIR, max: 31.5 } };

  function crsSuffix(code) {
    const c = CRS_LIST.find((x) => x.code === code);
    return c ? c.ek : "wgs84";
  }

  // Her kaydın boylam aralığı (tüm köşeleri).
  function lonRanges(fc) {
    const out = [];
    for (const f of (fc && fc.features) || []) {
      if (!f.geometry) continue;
      let lo = Infinity, hi = -Infinity;
      const walk = (c) => {
        if (typeof c[0] === "number") { lo = Math.min(lo, c[0]); hi = Math.max(hi, c[0]); } else c.forEach(walk);
      };
      walk(f.geometry.coordinates || (f.geometry.geometries || []).map((g) => g.coordinates));
      if (lo <= hi) out.push([lo, hi]);
    }
    return out;
  }

  // Seçilen TM diliminin dışına taşan kayıt sayısı (en az bir köşesi dilim dışında).
  function tmOutside(fc, code) {
    const z = TM[code];
    if (!z) return 0;
    return lonRanges(fc).filter(([lo, hi]) => lo < z.min || hi > z.max).length;
  }

  // Önerilen dilim: dışarıda daha az kayıt kalan (eşitse TM30: İstanbul'un çoğu 28,5°D'nin doğusunda).
  function tmRecommended(fc) {
    return tmOutside(fc, "EPSG:5253") < tmOutside(fc, "EPSG:5254") ? "EPSG:5253" : "EPSG:5254";
  }

  // Bilgi notu (engellemez): seçilen TM dilimi verinin bir kısmını kapsamıyorsa.
  function crsNote(fc, code) {
    const z = TM[code];
    const n = z ? tmOutside(fc, code) : 0;
    if (!n) return "";
    const total = lonRanges(fc).length;
    const yon = code === "EPSG:5254" ? "batısında (ör. Silivri, Çatalca)" : "doğusunda";
    const oner = TM[tmRecommended(fc)].ad;
    return `${n === total ? "Verinin tamamı" : `${total} kayıttan ${n} tanesi`} ${z.ad} diliminin ` +
      `(${String(z.min).replace(".", ",")}°–${String(z.max).replace(".", ",")}°D) dışında, 28,5°D'nin ${yon}. ` +
      `Dönüşüm yapılır, ancak dilim dışında ölçek bozulması artar` + (oner !== z.ad ? `; bu sonuç için ${oner} önerilir.` : ".");
  }

  root.GeoExport = { slugify, fileStem, toGeoJSON, toWKT, toCSV, CRS_LIST, crsSuffix, tmOutside, tmRecommended,
                     crsNote };
})(typeof window !== "undefined" ? window : globalThis);

/* Cevap akışı: adım satırları ve zamanlama yardımcıları (window.GeoAnim).
   Saf fonksiyonlar; DOM ve harita index.html'de. Satırlar yalnızca cevaptaki gerçek alanlardan üretilir:
   alan yoksa satır da yoktur (uydurma sayı yazılmaz). Birim testleri: tests/js/anim_test.html. */
(function (root) {
  "use strict";

  // Yer seçiminde adaylar arasındaki en az mesafe (app/site_selection.py YARICAP_M ile aynı; test bunu denetler).
  const ADAY_ARALIK_M = 500;

  const sayi = (v) => typeof v === "number" ? Number.isFinite(v) : (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v)));
  const dolu = (v) => v !== null && v !== undefined && String(v).trim() !== "";
  const fmt = (n, ondalik = 0) => new Intl.NumberFormat("tr-TR", { maximumFractionDigits: ondalik }).format(Number(n));
  const mesafe = (m) => (m < 1000 ? `${Math.round(m)} m`
    : new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 1 }).format(m / 1000) + " km");

  // Özel adın bulunma hâli: "Kadıköy'de", "Üsküdar'da", "Beşiktaş'ta", "Fatih'te", "Esenyurt'ta".
  // Son ünlüye göre a/e; sert ünsüzle (f, s, t, k, ç, ş, h, p) biten adda d → t.
  function bulunma(ad) {
    const s = String(ad || "").trim();
    if (!s) return "";
    const k = s.toLocaleLowerCase("tr").replace(/[^a-zçğıöşü]/g, "");
    const unlu = [...k].reverse().find((c) => "aeıioöuü".includes(c)) || "e";
    const ek = "aıou".includes(unlu) ? "a" : "e";
    const son = k.slice(-1);
    return `${s}'${"fstkçşhp".includes(son) ? "t" : "d"}${ek}`;
  }

  // SQL'in dış sorgusundaki tek ilçe süzgeci: ilce_norm = norm('Üsküdar'). Birden çok ya da hiç yoksa null.
  function sqlIlce(sql) {
    const adlar = [...String(sql || "").matchAll(/ilce_norm\s*=\s*norm\(\s*'((?:[^']|'')+)'\s*\)/gi)]
      .map((m) => m[1].replace(/''/g, "'"));
    const tek = [...new Set(adlar.map((a) => a.toLocaleLowerCase("tr")))];
    return tek.length === 1 ? adlar[0] : null;
  }
  // SQL'deki tek mesafe koşulu: ST_DWithin(a, b, 500) → 500. Farklı mesafeler varsa null.
  function sqlMesafe(sql) {
    const s = String(sql || "");
    const m = [];
    for (const x of s.matchAll(/ST_DWithin\s*\(/gi)) {
      let i = x.index + x[0].length, derin = 1;
      const bas = i;
      while (i < s.length && derin > 0) { if (s[i] === "(") derin++; else if (s[i] === ")") derin--; i++; }
      const son = s.slice(bas, i - 1).match(/,\s*(\d+(?:\.\d+)?)\s*$/);   // son argüman sayıysa
      m.push(son ? Number(son[1]) : NaN);
    }
    if (m.some(Number.isNaN)) return null;
    const tek = [...new Set(m)];
    return tek.length === 1 ? tek[0] : null;
  }

  const AGIRLIK_AD = { talep: "talep", rekabet: "rekabet", erisim: "erişim" };
  const KARNE_OLCU = [["hastane_m", "hastane"], ["rayli_m", "raylı sistem"], ["eczane_m", "eczane"],
                      ["okul_m", "okul"], ["park_m", "park"]];
  const BIRIM = { ilceler: "ilçe", mahalleler: "mahalle", mahalle_karnesi: "mahalle" };

  function liste(ad) {
    if (ad.length < 2) return ad.join("");
    return ad.slice(0, -1).join(", ") + " ve " + ad[ad.length - 1];
  }

  // Referans yer ve konum: sorgunun dayandığı nokta (önce gösterilir).
  function baslangic(data) {
    const out = [];
    if (data._konum) out.push("Konumun haritaya eklendi");
    (Array.isArray(data.referans) ? data.referans : []).slice(0, 2).forEach((r) => {
      if (!r || !dolu(r.ad)) return;
      out.push(sayi(r.mesafe_m) && +r.mesafe_m > 0 ? `${r.ad} bulundu · ${mesafe(+r.mesafe_m)} çevresi` : `${r.ad} bulundu`);
    });
    return out;
  }

  function yerSecimi(a) {
    const out = [];
    if (dolu(a.ilce) && !a.merkez) out.push(`${a.ilce} sınırı yüklendi`);
    if (sayi(a.hucre_sayisi)) {
      const w = a.agirlik || {};
      const ol = Object.keys(AGIRLIK_AD).filter((k) => !(k in w) || +w[k] > 0).map((k) => AGIRLIK_AD[k]);
      out.push(`${fmt(a.hucre_sayisi)} H3 hücresi puanlandı${ol.length ? " · " + ol.join(", ") : ""}`);
    }
    if (sayi(a.mevcut_sayisi) && dolu(a.kategori_ad)) out.push(`Mevcut ${fmt(a.mevcut_sayisi)} ${a.kategori_ad} hesaba katıldı`);
    const n = Array.isArray(a.adaylar) ? a.adaylar.length : 0;
    if (n > 1) out.push(`En iyi ${fmt(n)} aday seçildi · en az ${fmt(ADAY_ARALIK_M)} m aralıkla`);
    else if (n === 1) out.push("En uygun aday seçildi");
    else out.push("Uygun aday bulunamadı");
    return out;
  }

  function alanSatiri(a) {
    if (!dolu(a.ilce) || a.merkez) return sayi(a.hucre_sayisi) ? `${fmt(a.hucre_sayisi)} H3 hücresi oluşturuldu` : null;
    return `${a.ilce} sınırı yüklendi${sayi(a.hucre_sayisi) ? ` · ${fmt(a.hucre_sayisi)} H3 hücresi` : ""}`;
  }

  function sicakNokta(a) {
    const out = [alanSatiri(a)];
    if (sayi(a.toplam_sayi) && dolu(a.kategori_ad)) out.push(`${fmt(a.toplam_sayi)} ${a.kategori_ad} hücrelere dağıtıldı`);
    if (a.moran && dolu(a.moran.yorum)) out.push(`Kümelenme sınandı · ${a.moran.yorum}`);
    if (sayi(a.sicak_sayisi) && sayi(a.soguk_sayisi)) {
      out.push(`${fmt(a.sicak_sayisi)} sıcak, ${fmt(a.soguk_sayisi)} soğuk nokta hücresi bulundu`);
    }
    return out.filter(Boolean);
  }

  function hizmetAcigi(a) {
    const out = [alanSatiri(a)];
    if (dolu(a.kategori_ad)) out.push(`Nüfus ile ${a.kategori_ad} arzı karşılaştırıldı`);
    if (sayi(a.acik_sayisi)) {
      out.push(+a.acik_sayisi > 0
        ? `${fmt(a.acik_sayisi)} hücrede açık bulundu${sayi(a.acik_nufus) ? ` · yaklaşık ${fmt(a.acik_nufus)} kişi` : ""}`
        : "Belirgin bir hizmet açığı bulunmadı");
    }
    return out.filter(Boolean);
  }

  function karne(p) {
    const out = [`${p.ad} bulundu${dolu(p.ilce) ? " · " + p.ilce : ""}`];
    const olc = KARNE_OLCU.filter(([k]) => sayi(p[k])).map(([, ad]) => ad);
    if (olc.length) out.push(`${liste(olc).replace(/^./, (c) => c.toLocaleUpperCase("tr"))} uzaklığı ölçüldü`);
    if (sayi(p.deger)) {
      out.push(`Erişim skoru ${fmt(p.deger, 1)}${sayi(p.istanbul_sira) ? ` · İstanbul'da ${fmt(p.istanbul_sira)}. sırada` : ""}`);
    }
    return out;
  }

  /* Adım satırları. data: /api/ask cevabı (_konum: istemcinin gönderdiği konum).
     ctx (isteğe bağlı, sayfanın sonuçtan çıkardıkları):
       kategoriler: sonuçtaki kategori adları (okunur, tekil: "eczane"), tek kategoride sayı satırında kullanılır
       geomTable: sonucun geometri tablosu (ilceler, mahalleler, poi, mahalle_karnesi …)
       ilkAd: ilk sonucun okunur adı ("Kadıköy İskelesi"); tek sonuçlu listede satır onunla yazılır */
  function adimlar(data, ctx = {}) {
    if (!data) return [];
    const out = baslangic(data);
    const a = data.analiz;
    if (a && a.tur === "yer_secimi") return out.concat(yerSecimi(a));
    if (a && a.tur === "sicak_nokta") return out.concat(sicakNokta(a));
    if (a && a.tur === "hizmet_acigi") return out.concat(hizmetAcigi(a));

    const res = data.sonuc;
    if (!res) return out;   // mevcut veriyle cevaplanamayan soru: veri adımı yok
    const rows = Array.isArray(res.rows) ? res.rows : [];
    const n = Number(res.row_count) || 0;
    const nTxt = `${fmt(n)}${res.truncated ? "+" : ""}`;
    if (n === 0) return out.concat(["Veriler tarandı · eşleşen kayıt yok"]);

    const geo = ctx.geomTable || null;
    if (n === 1 && rows[0] && (geo === "mahalle_karnesi" || sayi(rows[0].istanbul_sira)) && dolu(rows[0].ad)) {
      return out.concat(karne(rows[0]));
    }

    const metrik = rows.filter((p) => sayi(p.deger));
    if (n > 1 && metrik.length) {
      const birim = BIRIM[geo] || "sonuç";
      const etiket = dolu(data.deger_etiketi) ? String(data.deger_etiketi).replace(/^./, (c) => c.toLocaleLowerCase("tr")) : "değer";
      out.push(`${nTxt} ${birim} için ${etiket} hesaplandı`);
      const hi = metrik.reduce((x, y) => (+y.deger > +x.deger ? y : x));
      if (dolu(hi.ad)) out.push(`En yüksek değer: ${hi.ad} · ${fmt(hi.deger, 2)}`);
      return out;
    }

    // Düz liste: "Üsküdar'da 195 eczane bulundu"
    const ilceler = [...new Set(rows.map((p) => p.ilce).filter(dolu))];
    const ilce = ilceler.length === 1 && rows.every((p) => dolu(p.ilce)) ? ilceler[0] : sqlIlce(data.sql);
    const kat = Array.isArray(ctx.kategoriler) ? ctx.kategoriler.filter(dolu) : [];
    const ne = kat.length === 1 ? kat[0] : (BIRIM[geo] || "sonuç");
    const d = sqlMesafe(data.sql);
    if (d !== null && !(data.referans || []).some((r) => r && +r.mesafe_m === d)) out.push(`Mesafe koşulu uygulandı · ${mesafe(d)}`);
    if (n === 1 && dolu(ctx.ilkAd)) out.push(`${ctx.ilkAd} bulundu`);   // tek sonuç: adıyla
    else out.push(`${ilce ? bulunma(ilce) + " " : ""}${nTxt} ${ne} bulundu${kat.length > 1 ? " · " + liste(kat) : ""}`);
    if (data.rota && n > 0) out.push("Yol tarifinin hedefi seçildi");
    return out;
  }

  // Metni kelimelere böler (boşluklar korunur: birleştirince aynı metin).
  function kelimeler(metin) {
    return String(metin || "").match(/\S+\s*/g) || [];
  }

  /* Panel zaman çizelgesi (ms). Toplam en çok `ust` ms: adımlar ~250 ms arayla, ardından metin
     (kelime başına en çok 35 ms, toplam ≤ 1100 ms), satırlar 70 ms arayla, en son özet. Sığmazsa
     her parça orantılı kısaltılır. */
  function zamanlama({ adim = 0, kelime = 0, satir = 0, ust = 2600 } = {}) {
    let ara = 250, metin = Math.min(1100, kelime * 35), sAra = 70;
    const top = () => adim * ara + metin + satir * sAra + 150;
    const t = top();
    if (t > ust) { const k = (ust - 150) / (t - 150); ara *= k; metin *= k; sAra *= k; }
    const metinBas = adim * ara;
    const satirBas = metinBas + metin;
    const ozet = satirBas + satir * sAra;
    return { adimAra: ara, metinBas, metinSure: metin, satirBas, satirAra: sAra, ozet, toplam: ozet + 150 };
  }

  root.GeoAnim = { ADAY_ARALIK_M, adimlar, bulunma, sqlIlce, sqlMesafe, kelimeler, zamanlama };
})(window);

"""Sıcak nokta analizi (app/hotspot.py): Gi*, FDR, Moran's I. esda kuruluysa sonuçlar PySAL ile karşılaştırılır."""
import math

import h3
import numpy as np
import pytest

from app import hotspot as hs


def _alan(seed=0, delik=True):
    """Kadıköy civarında 8 halkalık (217) H3 çözünürlük 9 hücresi; bir kenarda yoğun bir küme. delik: birkaç
    hücre çıkarılır (komşu sayıları eşitsiz olsun, kenar etkisi de sınansın)."""
    rng = np.random.default_rng(seed)
    merkez = h3.latlng_to_cell(40.99, 29.03, 9)
    hucreler = sorted(h3.grid_disk(merkez, 8))
    if delik:
        cikar = set(sorted(h3.grid_disk(h3.latlng_to_cell(40.995, 29.04, 9), 1)))
        hucreler = [h for h in hucreler if h not in cikar]
    kume = set(h3.grid_disk(h3.latlng_to_cell(40.98, 29.02, 9), 2))
    x = np.array([rng.poisson(6 if h in kume else 1) for h in hucreler], dtype=float)
    return hucreler, x


def test_gi_star_formula_and_cluster():
    hucreler, x = _alan()
    i, j = hs.komsu_ciftleri(hucreler)
    assert all((a, a) in set(zip(i.tolist(), j.tolist())) for a in range(len(hucreler)))   # kendisi dahil
    z, p = hs.gi_star(x, i, j)
    # elle: ilk hücre
    n, xbar = len(x), x.mean()
    S = math.sqrt((x ** 2).mean() - xbar ** 2)
    kom = j[i == 0]
    W = len(kom)
    beklenen = (x[kom].sum() - xbar * W) / (S * math.sqrt((n * W - W * W) / (n - 1)))
    assert z[0] == pytest.approx(beklenen) and p[0] == pytest.approx(math.erfc(abs(beklenen) / math.sqrt(2)))
    # yoğun kümenin merkezi sıcak, %99
    k = hucreler.index(h3.latlng_to_cell(40.98, 29.02, 9))
    assert z[k] > 3 and hs.siniflar(z, p)[k] == 3


def test_zero_variance_and_zeros_matter():
    hucreler, _ = _alan(delik=False)
    i, j = hs.komsu_ciftleri(hucreler)
    z, p = hs.gi_star(np.zeros(len(hucreler)), i, j)
    assert not z.any() and (p == 1).all() and not hs.siniflar(z, p).any()
    # sıfırlar alanın parçası: yalnızca dolu hücreler alınırsa tek bir yığın "sıcak" sayılmaz
    x = np.zeros(len(hucreler))
    x[:5] = 3
    assert hs.gi_star(x, i, j)[0].max() > 0


def test_fdr():
    p = np.array([0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205, 0.212, 0.216])
    # BH, α = 0,05, m = 10: eşikler 0,005 0,01 0,015 ... → p_(2) = 0,008 sağlar, p_(3) = 0,039 > 0,015
    assert hs.fdr_esik(p, 0.05) == 0.008
    assert hs.fdr_esik(np.array([0.5, 0.9]), 0.05) == -1
    q = hs.fdr_q(p)
    assert all((q <= 0.05) == (p <= 0.008))
    assert q[0] == pytest.approx(0.01) and q[1] == pytest.approx(0.04)
    # z = 2,5 → p = 0,0124: 3. sırada; BH %95 eşiği 0,05 × 3/4 = 0,0375 geçilir, %99 eşiği 0,0075 geçilmez
    z = np.array([4, -4, 2.5, 0.1])
    pz = hs._normal_p(z)
    assert hs.siniflar(z, pz).tolist() == [3, -3, 2, 0]
    # FDR olmadan %99'u geçecek bir p (0,009), 10 testte yalnızca %90'da kalır (eşikler 0,001 / 0,005 / 0,01)
    z = np.r_[2.61, np.zeros(9)]
    assert hs._normal_p(z)[0] < 0.01 and hs.siniflar(z, hs._normal_p(z))[0] == 1


def test_eb_oran():
    r = hs.eb_oran([0, 10], [500, 500], [0.001, 0.001], K=500)
    assert r.tolist() == pytest.approx([5.0, 105.0])      # (0 + 0,5) / 1000 × 10 000; (10 + 0,5) / 1000 × 10 000


def test_moran_sign():
    hucreler, x = _alan()
    i, j = hs.komsu_ciftleri(hucreler, kendisi=False)
    m = hs.moran(x, i, j)
    assert m["I"] > 0.2 and m["p"] < 0.001 and m["beklenen"] == pytest.approx(-1 / (len(x) - 1))
    # dama tahtası değil ama karıştırınca kümelenme kaybolur
    rng = np.random.default_rng(1)
    assert abs(hs.moran(rng.permutation(x), i, j)["I"]) < 0.1


def _perm_sinif(x, i, j, P=hs.PERMUTASYON):
    b, k, yon = hs.kosullu_permutasyon(x, i, j, P)
    return hs.siniflar(yon, hs.p_permutasyon(b, k, P))


def test_permutation_sanity():
    """Değerler beş kez karıştırılınca (mekânsal yapı yok) FDR sonrası anlamlı hücre oranı en gevşek FDR
    düzeyinin (%10) altında kalır; gerçek kümede belirgin biçimde daha yüksektir."""
    hucreler, x = _alan(delik=False)
    i, j = hs.komsu_ciftleri(hucreler)
    gercek = (_perm_sinif(x, i, j) != 0).mean()
    rng = np.random.default_rng(7)
    oranlar = [(_perm_sinif(rng.permutation(x), i, j) != 0).mean() for _ in range(5)]
    assert np.mean(oranlar) <= 1 - min(hs.GUVEN) and gercek > 0.03 and gercek > 3 * np.mean(oranlar)


def test_kosullu_permutasyon():
    hucreler, x = _alan(delik=True)
    i, j = hs.komsu_ciftleri(hucreler)
    b, k, yon = hs.kosullu_permutasyon(x, i, j, 199)
    assert ((b >= 0) & (b <= 199) & (k <= 199)).all() and (b + k >= 199).all()   # her permütasyon ≥ ya da ≤
    # aynı tohum aynı sonuç; küme merkezi üst uçta
    b2, k2, _ = hs.kosullu_permutasyon(x, i, j, 199)
    assert (b == b2).all() and (k == k2).all()
    m = hucreler.index(h3.latlng_to_cell(40.98, 29.02, 9))
    assert yon[m] == 1 and b[m] == 0
    p = hs.p_permutasyon(b, k, 199)
    assert p[m] == pytest.approx(2 / 200) and p.max() <= 1
    # ada (komşusu yok): rastgele toplam kendi değeri, p = 1
    bi, ki, _ = hs.kosullu_permutasyon(np.array([1.0, 5.0]), np.array([0, 1]), np.array([0, 1]), 9)
    assert hs.p_permutasyon(bi, ki, 9).tolist() == [1.0, 1.0]


def test_k_sec():
    e = lambda zs: [{"k": k + 1, "z": z} for k, z in enumerate(zs)]  # noqa: E731
    assert hs.k_sec(e([2, 5, 4, 6, 3, 1])) == (2, "tepe")          # ilk tepe (sonraki daha yüksek olsa da)
    # tepe yok, eğri düzleşiyor: ilk adım +10; 3 → 4 artışı 2 < 0,25 × 10 → k = 3
    assert hs.k_sec(e([10, 20, 26, 28, 29, 30])) == (3, "duzlesme")
    # tepe yok, düzleşmiyor: üst sınır
    assert hs.k_sec(e([1, 2, 3, 4, 5, 6])) == (hs.DUZLESME_UST_K, "ust_sinir")
    # baştan düşüyor: üst sınıra kadar en yüksek z
    assert hs.k_sec(e([6, 5, 4, 3, 2, 1])) == (1, "en_yuksek")
    assert hs.k_sec(e([None, 3, 1, 2, 2, 2])) == (2, "tepe")
    assert hs.k_sec(e([1, 2, 3, 4, 5, 6]), "en_yuksek") == (6, "en_yuksek")   # önceki kural
    assert "eğrinin düzleştiği mesafe seçildi" in hs.komsuluk_metni(3, 2.8, "duzlesme")
    assert hs.halka_km(9, 2) == pytest.approx(2 * 0.3, rel=0.2)    # çözünürlük 9 komşu merkezleri ~0,3 km


# ---------------- PySAL esda ile karşılaştırma ----------------
def _w(hucreler):
    libpysal = pytest.importorskip("libpysal")
    i, j = hs.komsu_ciftleri(hucreler, kendisi=False)
    komsu = {a: [] for a in range(len(hucreler))}
    for a, b in zip(i.tolist(), j.tolist()):
        komsu[a].append(b)
    return libpysal.weights.W(komsu, silence_warnings=True)


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_gi_star_matches_esda(seed):
    esda = pytest.importorskip("esda")
    hucreler, x = _alan(seed)
    w = _w(hucreler)
    g = esda.G_Local(x, w, transform="B", star=True, permutations=0)
    z, p = hs.gi_star(x, *hs.komsu_ciftleri(hucreler))
    np.testing.assert_allclose(z, g.Zs, rtol=1e-9, atol=1e-9)
    np.testing.assert_allclose(p, 2 * g.p_norm, rtol=1e-9, atol=1e-12)   # esda p_norm tek yönlü


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_permutation_matches_esda(seed):
    """Koşullu permütasyon: esda'nın kimlik tablosuyla, esda G_Local(star=True) p_sim ("directed": gözlenenin
    düştüğü uçtaki permütasyon sayısı) birebir aynı; iki yönlü p bunun iki katıdır."""
    esda = pytest.importorskip("esda")
    from esda.crand import vec_permutations
    hucreler, x = _alan(seed)
    w = _w(hucreler)
    P, tohum = 199, 100 + seed
    g = esda.G_Local(x, w, transform="B", star=True, permutations=P, seed=tohum, n_jobs=1,
                     keep_simulations=False)
    i, j = hs.komsu_ciftleri(hucreler)
    kimlik = vec_permutations(int(np.bincount(i[i != j]).max()), len(x), P, tohum)
    b, k, _ = hs.kosullu_permutasyon(x, i, j, P, kimlikler=kimlik)
    yonlu = (np.minimum(b, P - b) + 1) / (P + 1)
    np.testing.assert_allclose(yonlu, g.p_sim, rtol=1e-6)
    assert (hs.p_permutasyon(b, k, P) >= yonlu).all()


@pytest.mark.parametrize("kendisi", [False, True])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_bv_lisa_matches_esda(seed, kendisi):
    """Çift değişkenli yerel Moran: I ve kadranlar esda Moran_Local_BV ile aynı; esda'nın kimlik tablosuyla
    permütasyon p'si (directed) birebir. kendisi=True: uygulamadaki kurulum (hücrenin kendi arzı halkada,
    permütasyonda sabit). Bağ olmasın diye sürekli değerler."""
    esda = pytest.importorskip("esda")
    from esda.crand import vec_permutations
    from libpysal.weights import fill_diagonal
    hucreler, _ = _alan(seed)
    rng = np.random.default_rng(seed)
    x, y = rng.normal(size=len(hucreler)), rng.gamma(2.0, size=len(hucreler))
    w = fill_diagonal(_w(hucreler), 1.0) if kendisi else _w(hucreler)
    P, tohum = 199, 300 + seed
    bv_esda = esda.Moran_Local_BV(x, y, w, transformation="r", permutations=P, seed=tohum, keep_simulations=False)
    i, j = hs.komsu_ciftleri(hucreler, kendisi=kendisi)
    kimlik = vec_permutations(int(np.bincount(i[i != j]).max()), len(x), P, tohum)
    bv = hs.bv_lisa(x, y, i, j, kimlikler=kimlik)
    np.testing.assert_allclose(bv["I"], bv_esda.Is, rtol=1e-9, atol=1e-12)
    g = np.where(bv["zx"] > 0, bv["buyuk"], bv["kucuk"])            # esda I'yı karşılaştırır: zx < 0 ise yön döner
    np.testing.assert_allclose((np.minimum(g, P - g) + 1) / (P + 1), bv_esda.p_sim, rtol=1e-6)
    # kadranlar: esda q 1 HH, 2 LH, 3 LL, 4 HL
    q = hs.acik_siniflari(bv["zx"], bv["gecikme"], np.zeros(len(x)))
    harita = {1: "yuksek_yuksek", 2: "dusuk_yuksek", 3: "dusuk_dusuk", 4: "acik"}
    assert [harita[v] for v in bv_esda.q] == q.tolist()


def test_acik_siniflari():
    zx, gecikme = np.array([1.0, 1.0, -1.0, -1.0, 1.0]), np.array([-1.0, 1.0, -1.0, 1.0, -1.0])
    q = np.array([0.01, 0.01, 0.01, 0.01, 0.2])
    assert hs.acik_siniflari(zx, gecikme, q).tolist() == ["acik", "yuksek_yuksek", "dusuk_dusuk", "dusuk_yuksek",
                                                          "anlamsiz"]


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_moran_matches_esda(seed):
    esda = pytest.importorskip("esda")
    hucreler, x = _alan(seed)
    w = _w(hucreler)
    m = esda.Moran(x, w, transformation="r", permutations=0)
    ours = hs.moran(x, *hs.komsu_ciftleri(hucreler, kendisi=False))
    assert ours["I"] == pytest.approx(m.I, rel=1e-9)
    assert ours["beklenen"] == pytest.approx(m.EI, rel=1e-12)
    assert ours["z"] == pytest.approx(m.z_rand, rel=1e-9)
    assert ours["p"] == pytest.approx(m.p_rand, rel=1e-9)

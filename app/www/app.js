/* 퀀트봇 모의 운용 대시보드 — 조회 전용. 매수/매도/주문 기능 없음. */
(function () {
  "use strict";

  // 검증 스냅샷 가격 (2026-12-05 08:06 KST 기준, space-data.json과 동일)
  var SNAPSHOT_PRICES = { AAPL: 345.87, SCHD: 35.71, GLD: 346.91, MSFT: 450.0 };
  var SNAPSHOT_LABEL = "2026-12-05 08:06 검증 스냅샷";
  var TICKERS = ["AAPL", "SCHD", "GLD", "MSFT"];
  var QUOTE_URL =
    "https://query1.finance.yahoo.com/v7/finance/quote?symbols=" +
    TICKERS.join("%2C");

  var refreshBtn = document.getElementById("refreshBtn");
  var statusEl = document.getElementById("refreshStatus");

  function setStatus(text) {
    statusEl.textContent = text;
  }

  function setPrice(ticker, price) {
    var el = document.querySelector('.price[data-ticker="' + ticker + '"]');
    if (!el) return;
    el.textContent = "$" + price.toFixed(2);
    el.classList.add("updated");
  }

  function fetchWithTimeout(url, ms) {
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, ms);
    return fetch(url, { signal: controller.signal, cache: "no-store" })
      .then(function (res) {
        clearTimeout(timer);
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .catch(function (err) {
        clearTimeout(timer);
        throw err;
      });
  }

  function refreshQuotes() {
    refreshBtn.disabled = true;
    setStatus("시세를 불러오는 중…");
    fetchWithTimeout(QUOTE_URL, 8000)
      .then(function (data) {
        var results = data && data.quoteResponse && data.quoteResponse.result;
        if (!results || !results.length) throw new Error("빈 응답");
        var updated = 0;
        results.forEach(function (q) {
          var price = q && q.regularMarketPrice;
          if (typeof price === "number" && isFinite(price) && SNAPSHOT_PRICES[q.symbol] !== undefined) {
            setPrice(q.symbol, price);
            updated += 1;
          }
        });
        if (updated === 0) throw new Error("갱신된 종목 없음");
        var now = new Date();
        var stamp = now.toLocaleString("ko-KR", { timeZone: "Asia/Seoul" });
        setStatus(
          "시세 갱신됨 (" + stamp + " KST, " + updated + "종목). " +
          "주말에는 금요일 종가 기준일 수 있습니다. 평가액·수익률은 검증 스냅샷 기준 그대로입니다."
        );
      })
      .catch(function () {
        // 실패 시 검증 스냅샷 가격을 그대로 유지 (절대 지어낸 값으로 바꾸지 않음)
        setStatus(
          "시세 갱신 불가 — " + SNAPSHOT_LABEL + " 표시 중. " +
          "네트워크/CORS 문제일 수 있습니다. 주말에는 금요일 종가 기준일 수 있습니다."
        );
      })
      .finally(function () {
        refreshBtn.disabled = false;
      });
  }

  refreshBtn.addEventListener("click", refreshQuotes);

  // 탭 전환
  var tabButtons = Array.prototype.slice.call(
    document.querySelectorAll(".tabs button[data-tab]")
  );
  tabButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      tabButtons.forEach(function (b) {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-selected", b === btn ? "true" : "false");
      });
      document.querySelectorAll(".panel").forEach(function (panel) {
        panel.classList.toggle(
          "active",
          panel.id === "tab-" + btn.getAttribute("data-tab")
        );
      });
    });
  });
})();

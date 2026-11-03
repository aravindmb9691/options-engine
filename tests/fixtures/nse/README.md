# NSE fixtures

Small slices (10–130 rows) of real NSE public files, downloaded on 2026-11-03, so the tests
see the exact real headers, quirks (trailing commas, truncated `VAL_INLAKH`, `-` values) and numbers.
No network is used in tests.

| File | Source | Slice |
|---|---|---|
| `fo05JUL2024bhav.csv.zip` | old F&O bhavcopy, last old-format day | NIFTY 11-Jul, FINNIFTY 09-Jul/30-Jul (lot 40 vs 25), RELIANCE 25-Jul, their futures |
| `BhavCopy_NSE_FO_0_0_0_20240705_F_0000.csv.zip` | UDiFF F&O, same day | the same contracts, used for the format-equivalence test |
| `fo02JAN2018bhav.csv.zip` | old F&O | NIFTY, SBIN, NIFTYIT options; NIFTY/SBIN/BANKNIFTY futures; FUTIVX rows |
| `cm02JAN2018bhav.csv.zip`, `BhavCopy_NSE_CM_0_0_0_20240705_F_0000.csv.zip` | CM bhavcopy old / UDiFF | a few stocks + one BE-series row |
| `ind_close_all_*.csv` | index closes | Nifty 50, Bank, Fin Services, IT, Midcap Select, India VIX |
| `fo_secban_*.csv` | ban list (archive path) | full files; `fo_secban_empty.csv` is hand-made (empty-day format TODO(verify)) |
| `board_meetings_2018-01.json` | `/api/corporate-board-meetings` | 8 items incl. two intimations for one meeting |
| `announcements_2018-01-12.json` | `/api/corporate-announcements` | 4 results filings + 2 press releases |
| `holidays.json` | `/api/holiday-master?type=trading` | 5 FO + 2 CM entries |

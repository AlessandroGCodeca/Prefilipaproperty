# Bug hunt, 22 December 2026: findings so far

118 findings from 8 finished areas (20 high, 62 medium, 36 low). Some appear in two areas. "Reproduced" means the finder ran a script that shows the failure. A second agent was to try to disprove each one; where that has not happened, the finding says "not double-checked".

Not hunted yet: dashboard core, dashboard tabs, cards and documents, a full click-through, date changes, the latest pull requests.

To go on: workflow run `wf_e104d989-2a2` (finished areas are kept). Not committed; delete this file when done.

## enrichment_location

### [high] A flat scored while Overpass was down keeps 'transit 9999 m, 0 amenities' for good, even after the backfill gets a full answer

- Where: `modules/location_iq.py:442`
- Reproduced: yes; not double-checked
- When: Any listing scored during the Overpass outage running since 17 Nov (P1). Once Overpass answers again, the backfill completes these rows with the wrong transit and shops.
- Effect: Up to 50 of 100 location points are lost for good, which is up to 15 of the 30 location points in the deal score. The same flat is 40 STANDARD instead of 90 PRIME. The card and memo state '9999 m' to transit as a fact. Good flats drop down the list.
- Cause: run_location_scoring turns 'no answer' into the facts 9999.0 m and 0 amenities (lines 347-350, and nearest_transit/count_amenities with a Google key). Commit 055839e re-asks only the risk flags: run_risk_backfill fetches the same Overpass answer, with nearest_transit_m and the counts in it, but recomputes the score from the stored 9999/0 and never writes them. The row is then marked checked. An area-level geocode is worse: _risks_final is True at once, so it is never asked again at all.
- Suggested fix: Store NULL, not 9999/0, when no source answered. In run_risk_backfill, when risk['osm_ok'] is true and the stored transit is NULL or 9999 with 0 amenities, take transit and the three counts from risk, use them in compute_score and write them in update_location_risk. Treat 'no OSM answer' as not final for area rows too. Requeue once the existing rows with nearest_transit_m=9999 AND amenity_count=0. Show NULL as '—'.

### [high] One HTTP 5xx from the flood map's layer page turns flood checks off until the scheduler restarts, and each flat is marked checked

- Where: `modules/risk_data.py:440`
- Reproduced: yes; not double-checked
- When: SVP's or ÚÚR's map server answers 500/502/503 once on the first flood check after a start (maintenance, overload). The scheduler process runs for weeks. Separately, a single timed-out identify call while Overpass answers.
- Effect: Flats inside the Q100 flood area show flood as unknown for good, with the misleading advice 'check FLOOD_LAYER_IDS'. No step fails and nothing asks again.
- Cause: flood_layers_usable() maps any non-200 to meta={} and caches 'flood layer N not found' for the process; only a raised exception is retried, although the comment says an unreachable service is tried again. risk_data_cz._flood_layers_usable (line 60) does the same. In addition _risks_final() (location_iq.py:268) looks only at construction and noise, so a flood answer of None ('unreachable', HTTP 5xx, timeout) is stamped risk_checked_at and never asked again.
- Suggested fix: In both modules return (False, 'flood service HTTP n') without caching unless the status is 200 (or 404). Make a row due again when flood is None for a transient reason (unreachable / HTTP / service error), asking only the flood map, and re-pick stored rows whose flood_detail says so. A genuinely wrong layer id should stay final.

### [high] With a refused Google key every flat costs 2 refused Google calls and 3 identical Overpass queries, and one unanswered flat pauses Overpass for the whole run

- Where: `modules/location_iq.py:343`
- Reproduced: yes; not double-checked
- When: The live setup: a Google key without Places API (New), HTTP 403 (P6, 608 times), plus one point whose Overpass query fails.
- Effect: Triple load on the busy free servers, and after a single miss every other flat in the run is stored with unknown noise and construction, 9999 m transit and no shops. This amplifies P1 ('didn't answer for 44 of 45'). Without a key only the one flat is affected.
- Cause: A PlacesUnavailable refusal is not remembered, so nearest_transit and count_amenities each ask Google again for every flat, then each call _osm_counts, which runs the full Overpass query again although _assess just fetched it for that point. risk_data.fetch_osm counts failures per call, not per point, so one flat's three failed calls reach OSM_PAUSE_AFTER=3 and start the 15 minute pause.
- Suggested fix: Remember a Places refusal for the rest of the run (reset at the start of run_location_scoring) and log it once. When Google is refused or absent, use the transit and counts already in `risk` instead of a second fetch. Or cache fetch_osm's last point, including a None answer, so that a point counts once.

### [medium] Google geocoding accepts the country's own centre, or a place abroad, as the flat's location

- Where: `modules/location_iq.py:100`
- Reproduced: yes; not double-checked
- When: A key with the Geocoding API enabled, plus an empty address_raw (P4), a title used as the address (bazos.py:146), or a foreign flat such as 'Nesebar, Bulharsko' (P3). Google's answers here are simulated from its known behaviour, not called live. The live 'No geocode' lines suggest the owner's key currently gets no geocoding result.
- Effect: The flat gets a map pin in the middle of Slovakia and a location score for that spot, marked checked; near searches and travel times then use the pin. A Bulgarian flat is scored at Bulgarian coordinates in the Czech market. Mapy and Nominatim are never tried.
- Cause: _geocode_google takes results[0] with no check of the result's type, partial_match or country, and sends no components=country filter (region is only a bias, and Slovakia gets none). Mapy and Nominatim are both restricted to the country. Google answers an unmatched '<text>, Slovakia' with the country itself, and an empty address is sent as ', Slovakia'. Any result ends the provider search.
- Suggested fix: Return no result for an empty address in geocode_precise. Send components=country:SK/CZ. Reject a result whose types include 'country' or 'administrative_area_level_1', and any point that scraper.geo.as_pin rejects for the market, then try the next provider.

### [medium] A flat located from a vague address is never located again when its street address arrives

- Where: `database/listings.py:687`
- Reproduced: yes; not double-checked
- When: A Nehnutelnosti detail page times out on the first day (P8, 18 times), so the row is saved with the slug address 'Petržalka, Bratislava' and scored the same run. The next run reads the page and stores 'Nábrežná 12, Petržalka, Bratislava'.
- Effect: Noise, construction and flood stay 'too vague to judge' for good though the exact address is known, and score, transit and map position are the district centre's. A flat in a flood zone never gets its warning.
- Cause: upsert_listing drops the location row only when a map pin is new or moved. When address_raw changes from a district to a street, the row keeps the district centroid with geo_precision 'area', which _risks_final marks as final, and get_unscored_location picks only listings with no row.
- Suggested fix: In upsert_listing, when a non-empty address_raw differs from the stored one and the row has no portal pin, call _drop_location_score and clear location_tried_at. Restrict it to rows whose geo_precision is 'area', or to real address changes, to avoid paid re-geocoding. Backfill once for area rows whose address now has a house number.

### [medium] Google Places quota and server errors (429, 5xx, timeout) are stored as 'no transit, no shops'

- Where: `modules/location_iq.py:68`
- Reproduced: yes; not double-checked
- When: A working Places key that reaches its per-minute or daily quota during a 200-flat run (4 calls a flat), or a short Google outage.
- Effect: Every flat after the quota is hit permanently loses up to 50 location points. For HTTP 429/5xx no log line is written.
- Cause: _places_nearby raises only on 400/401/403. Any other error body has no 'places' key and returns [], which nearest_transit turns into 9999.0 and count_amenities into 0. Network exceptions also end as 9999.0 / 0. Nothing marks the row as incomplete and, as in the first finding, nothing asks again.
- Suggested fix: Raise PlacesUnavailable for any status other than 200 and for request exceptions, so the OSM answer already in `risk` is used; store NULL when neither source answered. tests/test_audit3_geo_enrich.py::test_request_error_fails_soft pins 9999.0 and needs updating.

### [medium] With a Google key the 'nearest' stop is only the nearest of the 20 most popular stops within 2 km

- Where: `modules/location_iq.py:62`
- Reproduced: yes; not double-checked
- When: A working Places key and any flat in Bratislava, Košice, Praha or Brno, where 2 km holds far more than 20 stops. The API's ranking is simulated here, not called live.
- Effect: Transit distance is overstated in exactly the dense areas with the best transit, and can cost the 30 transit points (limit 560 m).
- Cause: searchNearby (New) ranks by POPULARITY unless rankPreference is 'DISTANCE', and returns at most 20 places. The request sets maxResultCount 20 and no rankPreference, so taking the minimum distance over the results cannot find a minor stop at the door when more than 20 stops lie within 2 km.
- Suggested fix: Send "rankPreference": "DISTANCE" in _places_nearby for the transit request (harmless for the counts).

### [medium] With no network or a rejected key, every pending listing is still sent to Claude, and the step reports success

- Where: `modules/llm_enrichment.py:198`
- Reproduced: yes; not double-checked
- When: DNS down at the start of a run (9, 19, 20 and 21 Dec, P2), an expired key, or used-up credit.
- Effect: Hundreds of failing calls, each retried by the SDK (461 in the live runs), keep the run and its pipeline lock busy. The dashboard shows green steps, so nobody is told Claude did not answer.
- Cause: When batches.create fails, ask_json_many falls back to _ask_each over all requests, and _ask_json swallows each error as None. A connection, authentication or billing error is never treated as settling the matter for the rest. run_description_enrichment and run_address_enrichment then return 0, which the scheduler records as '✅ 0 descriptions parsed'.
- Suggested fix: In _ask_each, stop after an authentication/permission/billing error or 3 connection errors in a row and return None for the rest. Do not go one by one when the batch could not be created because of a connection or authentication error. Have the enrichment steps raise when requests were sent and none was answered, as OsmUnreachable does.

### [medium] One failed status poll abandons a running Claude batch without cancelling it, and everything is asked again at full price

- Where: `modules/llm_enrichment.py:196`
- Reproduced: yes; not double-checked
- When: The connection drops during the up to 20 minute wait: the computer sleeps mid-run or the network blips (P2), for longer than the SDK's own retries.
- Effect: The same reads are paid twice, the batch at half price plus every one at full price. That includes the title-deed reads on the most expensive model at high effort.
- Cause: A single try covers create, retrieve, cancel and results. Any exception from batches.retrieve (or while reading results) drops into _ask_each(requests) for all requests. The batch already submitted is neither cancelled nor read, and answers already collected are thrown away.
- Suggested fix: Separate the phases. Only a failed create falls back to one by one. A failed poll is logged and polled again until the deadline. If the batch must be given up, try to cancel it, read whatever results exist and ask only the unanswered requests.

### [medium] Nominatim's quarter and neighbourhood centroids count as street-precise, so a flat gets a false 'no noise, no construction, no flood'

- Where: `modules/risk_data.py:71`
- Reproduced: yes; not double-checked
- When: An address like 'Dlhé diely, Bratislava' geocoded by Nominatim, which is the last provider and the only one without a working key.
- Effect: Noise, construction and flood are judged at the middle of the quarter and shown as '✅ Clear' for a flat that may stand by a motorway or in the flood area; the score gets full points for them.
- Cause: _NOMINATIM_STREET includes 'neighbourhood' and 'quarter', which are areas up to a few kilometres across. The same place from Mapy (municipality_part) or Google (neighborhood) is 'area', and the README says a flag for an address that only geocodes to a centroid is stored as unknown.
- Suggested fix: Remove 'neighbourhood' and 'quarter' from _NOMINATIM_STREET, and consider 'residential' when the result's category is landuse. Stored rows don't record what matched, so re-geocode 'street' rows with coords_source='geocode' whose address has no street.

### [medium] When no geocoder can be reached Location IQ reports '✅ 0 scored', and a refused Google Geocoding key leaves no trace

- Where: `modules/location_iq.py:333`
- Reproduced: yes; not double-checked
- When: DNS down when a run starts (P2, four days in December), or a key without the Geocoding API.
- Effect: A step that located nothing shows green, and the owner never learns that the Google key does no geocoding. Every flat costs a wasted call and gets the weaker provider.
- Cause: A network failure and 'address not found' both come back as (None, None, ''). The run logs 'No geocode', stamps location_tried_at and never counts failures. _check_osm sees asked=0 and passes. _geocode_google ignores the 'status' field, so REQUEST_DENIED or OVER_QUERY_LIMIT writes no log line.
- Suggested fix: Let the geocoders tell 'no result' from 'no answer'. Don't stamp location_tried_at on no answer, and raise at the end when most of at least 3 addresses got none. In _geocode_google log a status other than OK/ZERO_RESULTS once per run and stop asking after REQUEST_DENIED.

### [low] A listing parsed from its short card text is never parsed again when the full ad text arrives

- Where: `database/listings.py:657`
- Reproduced: yes; not double-checked
- When: Bazos.cz: the detail request fails on the first visit, so the card text is stored and parsed the same run (bazos_cz.py:153-185). The next run reads the page and stores the full text.
- Effect: Parking, balcony, furnishing and condition from the full ad are missed, so the rent estimate and the condition points of the deal score stay too low.
- Cause: upsert_listing replaces the description but leaves desc_parsed=1, and get_unparsed_descriptions picks only desc_parsed 0 or NULL. The module's premise 'these fields don't change' fails when the first text was only the card's.
- Suggested fix: In upsert_listing set desc_parsed=0 when the new non-empty description is materially longer than the stored one (for example 1.5 times). Small edits then don't cost a new Claude call.

### [low] Flats abroad and flats without an address go through the geocoders again on every run, with no back-off

- Where: `modules/location_iq.py:332`
- Reproduced: yes; not double-checked
- When: P3 ('No geocode: Nesebar, Bulharsko', 46 times) and P4 ('No geocode:' with nothing after it, 28 times).
- Effect: Wasted and possibly paid geocoder calls every day, and a warning the owner can't act on.
- Cause: location_tried_at only orders the queue. Whenever fewer than `limit` listings wait, every earlier failure is asked again, up to three providers each. An empty address is still passed on, and with a Google key it is sent as ', Slovakia'. The warning prints only the address, so an empty one identifies no listing.
- Suggested fix: Skip an empty address without any call and log the listing id. Ask a failed address again only after about 14 days or when address_raw changes; clear location_tried_at on that change. Keeping foreign flats out of the Czech market belongs to the scrapers.

### [low] In the risk backfill a geocoder outage turns an old row into 'address too vague' for good

- Where: `modules/location_iq.py:435`
- Reproduced: yes; not double-checked
- When: A row from before the real risk data (for example a listing inactive or rejected until now, which was therefore never backfilled) comes up while DNS is down.
- Effect: Its noise, construction and flood stay unknown for good although the address is exact.
- Cause: For a row without geo_precision, a failed _geocode falls back to the stored point with precision 'area'. _risks_final treats that as final, so risk_checked_at is stamped and the row is never due again.
- Suggested fix: When the geocode gets no answer, leave geo_precision and risk_checked_at NULL and only set risk_tried_at. Use 'area' only when a geocoder really answered with an area, or found nothing.

### [low] The risk backfill applies its 200-row limit across both markets before keeping one, so a market with due rows can get none

- Where: `modules/location_iq.py:417`
- Reproduced: yes; not double-checked
- When: More than 200 rows waiting in one market, normal after weeks of Overpass outage, while the other market's rows were asked more recently.
- Effect: The step reports '✅ 0 listings' while rows are due, so the affected market's risk answers arrive later than they should.
- Cause: get_location_rows_missing_risk(limit) picks the 200 least recently asked rows of all markets, and the caller filters by market afterwards. run_location_scoring filters first.
- Suggested fix: Pass market to get_location_rows_missing_risk and filter in the SQL with _market_sql before the LIMIT.

### [low] Public-transport times keep a Google element error as 'no way' for good, and a time asked at night for every hour

- Where: `modules/travel.py:97`
- Reproduced: yes; not double-checked
- When: The owner picks 'Public transport' on the map late in the evening, or Google returns an error for single elements of the matrix.
- Effect: Flats vanish from 'within N min' or show night-timetable times for good, with no warning, because the answer count looks complete.
- Cause: _google's field mask omits 'status', so an element that failed (for example RESOURCE_EXHAUSTED) looks like 'no route'; travel_times stores None and never asks again. The request also has no departureTime, so Google uses the moment of the click, and that answer is kept with no expiry.
- Suggested fix: Add 'status' to the field mask and store only elements with an OK status (ROUTE_EXISTS or ROUTE_NOT_FOUND). Send departureTime for the next weekday at 08:00 local time and say so beside the choice. Delete the stored transit rows once.

## scrapers_cz

### [high] iDNES listings lose the okres their card names: no benchmark, or a namesake's

- Where: `scraper/idnes.py:79`
- Reproduced: yes; not double-checked
- When: Any iDNES card such as 'Černokostelecká, Říčany, okres Praha-východ', the shape the code and tests/test_cz_scrapers.py:360 expect. It affects 6,167 of 6,258 municipalities (6.2 million people, from Havířov down).
- Effect: An under-priced flat outside the okres towns can never be GREEN or YELLOW: a flat 28% under the Říčany-area average shows WHITE with no regional median. The reverse also happens: an ordinary flat in Písek (okres Hradec Králové) or Kladno (okres Chrudim) is judged against another region's price.
- Cause: split_place() removes every 'okres …' part and stores only the town as district. engine/regional_prices_cz.okres_for_district knows only the 77 okres towns and names, so any other town resolves to no okres and median_source returns None. A village that shares its name with an okres town is judged against the wrong okres. With the okres kept, all 6,258 Czech municipalities resolve correctly.
- Suggested fix: In split_place, append the okres part to the district unless okres_for_district(district) already returns that same okres (keep 'Ostrava - Poruba' as the test expects). Then _town_key still gives the town's rent, because it reads the part before the comma. Backfill stored iDNES rows from address_raw, which still holds the okres, and drop their scores. Bezrealitky and Bazoš give only the town, so okres_for_district should also fall back to the municipality list in engine/property_tax_cz_data.json when the name is unique, as the Slovak side does with sk_municipalities.json. What live iDNES cards print could not be checked offline.

### [high] A flat abroad advertised on Bazoš.cz is graded as a flat in the seller's Czech town

- Where: `scraper/bazos_cz.py:85`
- Reproduced: yes; not double-checked
- When: A Bazoš.cz card titled 'Prodej apartmánu 2+kk 62 m2 Bulharsko, Slunečné pobřeží' at 1 950 000 Kč with the location 'Ostrava 702 00'. That P3 flats abroad reach Bazoš this way is inferred; the log quotes do not name the portal.
- Effect: A false GREEN: 48% below the Ostrava average, with Ostrava rent, tax and location applied to a Bulgarian flat. At 31 451 Kč/m² it also clears the regional floor, so cleanup does not remove it and it can raise an alert.
- Cause: listing_from_card takes the district from div.inzeratylok, which is the advertiser's Czech town and postcode, and nothing checks the title for a foreign country. No code in the app recognises flats abroad.
- Suggested fix: Add cz_common.is_abroad(place, title, url) and drop the card when it is true. Match country names as whole words in the nominative or after v/ve/na ('Bulharsko', 'v Bulharsku', 'Egypt', 'Kypr', 'Španělsko', 'Thajsko', 'Slovensko' …). Do not match street adjectives (Bulharská, Španělská, Italská), 'České Švýcarsko', or genitive and instrumental forms ('do Německa', 'hranice s Polskem').

### [medium] P3: iDNES and Bezrealitky store flats abroad as Czech listings, and Bezrealitky ones can never retire

- Where: `scraper/idnes.py:75`
- Reproduced: yes; not double-checked
- When: iDNES cards and Bezrealitky adverts in Bulgaria, Cyprus, Spain or Germany, which the live log shows on every run ('No geocode: Nesebar, Bulharsko', 46 times).
- Effect: These rows are counted as active Czech listings, geocoded again every run, and passed to the later steps including the Claude ones. They are never scored, because the place has no rent figure. EUR-priced ones are stored at price 0 and their detail page is fetched every run.
- Cause: Neither portal's parser checks the country. iDNES 'Nesebar, Bulharsko' becomes district 'Bulharsko', market cz. Bezrealitky (bezrealitky.py:201) drops the out-of-Czechia GPS pin but keeps the row. bezrealitky.run line 259 then calls touch_listings on every sitemap URL, which refreshes last_seen_at and sets is_active=1, so a stored row stays active even when its advert no longer yields a listing.
- Suggested fix: Recognise flats abroad in cz_common and call it from all three parsers. iDNES: any comma part of c-products__info that is a country name, or the URL slug ending in one. Bezrealitky: the address or city names a country, or a real GPS point (not 0,0 and not a swapped pair) lies outside the Czech box. Bazoš: the title or slug. For stored rows, have cz_common.cleanup(source) set is_active=0 on Czech rows whose district, address_raw or title is_abroad. In bezrealitky.run, call deactivate_listings([url]) when a page was read and listing_from_advert returned None, and leave such URLs out of touch_listings on later runs.

### [medium] With a ScraperAPI key, a proxied town page keeps the proxy's URL: the key is stored and shown, and no link is followed

- Where: `scraper/property_tax_rates.py:525`
- Reproduced: yes; not double-checked
- When: SCRAPER_API_KEY is set and a town site answers 403, 429 or 503, shows a CAPTCHA or drops the connection. README names Prešov, Levice, Martin and Nové Zámky among those that do. With SCRAPER_API_MODE=always it is every town.
- Effect: The API key is written to the database and shown on the TAX RATES tab as 'Open the document' and 'Source'. Blocked towns, the ones the proxy is for, never reach their ordinance: the first relative link is requested from api.scraperapi.com itself.
- Cause: fetch() builds the Doc from resp.url. For a proxied read that is https://api.scraperapi.com/?api_key=<KEY>&url=…. Reading.url, saved to property_tax_checks.source_url and property_tax_rates.source_url, then carries the key. _links() resolves relative links against api.scraperapi.com and compares sites with 'scraperapi.com', so it discards or misdirects every link. This is a sibling of P10.
- Suggested fix: In scraper/_http._via_scraperapi set resp.url to the target URL (ScraperAPI's sa-final-url header when present) before returning, which fixes every caller. In fetch(), also ignore a resp.url that starts with SCRAPER_API_BASE. Clean stored source_url values that contain 'api_key='.

### [medium] With a ScraperAPI key the tax reader offers Brotli again, which it cannot decode

- Where: `scraper/property_tax_rates.py:491`
- Reproduced: yes; not double-checked
- When: SCRAPER_API_KEY is set, default fallback mode, and a town that sends Brotli whenever offered. The code's own comment names bratislava.sk, humenne.sk and spisskanovaves.eu.
- Effect: Those towns' pages arrive as unreadable bytes with status 200, so the fallback is not triggered. They would be reported as having no readable rate, and a new year's rate would be missed.
- Cause: _get() removes 'br' from Accept-Encoding only on its own no-key path. With a key it calls scraper._http.get. Since c829575 (EF4) that reads the site directly first, with BROWSER_HEADERS' 'gzip, deflate, br'. Brotli is neither installed nor in requirements.txt. The existing test covers only the no-key path.
- Suggested fix: Use 'gzip, deflate' in scraper/_http.BROWSER_HEADERS, as nothing in the app can unpack Brotli. Extend test_brotli_is_not_asked_for to run with a key.

### [medium] A Czech ordinance whose download failed once is never read again

- Where: `modules/tax_rates_cz.py:135`
- Reproduced: yes; not double-checked
- When: The network drops, or sbirkapp.gov.cz answers 429 or 5xx, during the first run's roughly 2,150 downloads on 8 threads. DNS outages did hit this machine four times in December (P2).
- Effect: The municipality stays on the default local coefficient 1.0 for good, although its ordinance may set 2 to 5. The summary wrongly says the file is an 'old .doc files or scans'.
- Cause: read() turns any exception, including a timeout, DNS failure or HTTP 503, into a 'problem' string that is saved in cz_ordinances. The next run reads only ids not in that table ('new = [o for o in listed if o.id not in known]'), and only 'a scanned PDF%' rows are ever retried.
- Suggested fix: Do not save a row when src.text raised a requests exception; count those apart as 'not reached, tried again next time'. For rows already stored, treat as unread any problem that is not one of doc_from_bytes' own messages (scan, .doc, PDF could not be opened, archive).

### [medium] Clicking UPDATE TAX RATES while offline marks every village as checked for 30 days and wipes pending reviews

- Where: `modules/tax_rates.py:537`
- Reproduced: yes; not double-checked
- When: The button is pressed while DNS or the connection is down (P2: 9, 19, 20 and 21 December). Village reads fail immediately, so all of the roughly 2,800 fit in the 25 minutes.
- Effect: The next click says only the main towns were checked and nothing is due, so the villages keep the 1.35 fallback for a month with no warning. Earlier confirmed statuses and reviews waiting for a decision become 'site blocked', and accepting one answers 'Nothing to accept'.
- Cause: update() records every outcome, including 'blocked' from a connection error, with checked_at = now through INSERT OR REPLACE. The due list skips any village checked within RECHECK_DAYS, whatever its status. The replace also clears the stored candidate rates that accept() needs.
- Suggested fix: Stop the run with a clear message when the first batch all fail to connect, or when a DNS lookup fails. Do not let a 'blocked' outcome replace a stored candidate, and treat villages whose last status is 'blocked' as due again after a day.

### [medium] Horní Benešov is priced as Benešov near Prague: an okres town's name matches inside a longer town name

- Where: `engine/regional_prices_cz.py:150`
- Reproduced: yes; not double-checked
- When: A listing from any Czech portal whose district is one of these towns without its okres.
- Effect: A false GREEN: a flat in Horní Benešov at 37 500 Kč/m², 2% above its own okres average, is shown as 39% under market. Dlouhý Most errs the other way (39 291 used instead of 64 893).
- Cause: _town_pattern guards only what follows the name ('Benešov nad …'), not an adjective before it. 'Horní Benešov' (okres Bruntál), 'Dolní Benešov' (Opava), 'Starý Jičín' (Nový Jičín), 'Dlouhý Most' (Liberec), 'Uhelná Příbram' and 'Hrubý Jeseník' therefore resolve to the namesake okres.
- Suggested fix: Look the district's town up first in the municipality list (engine/property_tax_cz_data.json) as a whole name, longest match, and use its okres when unique. Fall back to the okres needles only when no municipality matches.

### [low] A DNS outage is taken for a site refusing us, so portals go through paid ScraperAPI for 6 hours

- Where: `scraper/_http.py:159`
- Reproduced: yes; not double-checked
- When: SCRAPER_API_KEY is set and DNS is down when a run starts, as on 9, 19, 20 and 21 December, followed by the hourly retry in the same scheduler process.
- Effect: When the network returns, every page of that portal goes through ScraperAPI and spends credits, although the portal answers directly. The log says the site 'turned the direct read away', which is untrue.
- Cause: get() (added in c829575) treats every requests.ConnectionError as the site turning this address away and calls _remember_blocked. A failed name lookup raises the same exception type. make_session does the same at line 185.
- Suggested fix: Do not remember or proxy when the cause is urllib3 NameResolutionError / socket.gaierror; re-raise it. More generally, forget the route when the ScraperAPI read also ends in a ConnectionError.

### [low] After 1 January the updater rewrites 2026 without repealed ordinances, so a repealed coefficient is charged again

- Where: `modules/tax_rates_cz.py:205`
- Reproduced: yes; not double-checked
- When: A town in the tables repeals its coefficient from 1.1.2027 without setting a new one, as Brno, Kladno and Prostějov did earlier. The owner then runs the update on 2 to 10 January, as modules/yearly.py advises.
- Effect: The December run charges the right 2027 coefficient, and the January run switches it back to the old one. In the example Benešov pays local 2.0 instead of 1.0, double the tax, for the whole year.
- Cause: Each run recomputes the TABLE_YEAR (2026) rows from only the ordinances valid today. Once an ordinance is repealed from 1 January, the 2026 reading loses it and equals the 2027 reading. _reading_year() then sees no change since TABLE_YEAR and goes back to the hand-checked 2026 table.
- Suggested fix: Never overwrite a row for a year before the current tax year when one exists (INSERT OR IGNORE for y < year). If there was no earlier run, compute past years from all stored ordinances rather than only those listed as valid now.

### [low] The scheduler and dashboard keep using 2026 property-tax rates after New Year until they are restarted

- Where: `config.py:225`
- Reproduced: yes; not double-checked
- When: 1 January 2027 passes while the containers stay up; the scheduler is suspended with the computer, not restarted.
- Effect: Rates stored for 2027 ('new rate ahead') are not charged, and UPDATE TAX RATES still works for 2026, although README says a rate is charged from its year. If only one of the two containers is restarted they use different years, so each can drop and redo the other's scores.
- Cause: TAX_YEAR = date.today().year is evaluated once at import. property_tax_sk._year() and property_tax_cz._year() read that constant, and both containers are long-running processes that nothing restarts at the year change.
- Suggested fix: Add config.tax_year(), which returns the .env TAX_YEAR or today's year on each call. Use it in both _year() functions, config.tax_rules, markets.tax_rules and wherever engine.financial uses its imported TAX_YEAR. Keep the constant for callers that patch it.

## finance

### [high] A purchase date typed the Slovak way (15.03.2024) breaks the PORTFOLIO tab for good, and the flat can't be edited or removed

- Where: `engine/portfolio.py:20`
- Reproduced: yes; not double-checked
- When: PORTFOLIO, Add a flat you own, date '15.03.2024' (the normal Slovak and Czech format) or just '2024', then ADD THIS FLAT.
- Effect: The page shows a red error on every load from then on. The whole portfolio and everything drawn after it (BACKTEST, the footer) disappear. The bad row can only be fixed directly in the database.
- Cause: "Bought on" and "First payment" are free text saved unchecked (database/portfolio.save_owned_flat). months_between() does int(start[:4]), int(start[5:7]), so any text that is not YYYY-MM raises ValueError. flat_numbers() runs for every flat before the edit and remove forms are drawn.
- Suggested fix: Validate and normalise both dates in save_owned_flat (accept YYYY-MM-DD, YYYY-MM and D.M.YYYY; otherwise raise ValueError, which the add form already shows; the edit form at portfolio.py:144 needs the same try). Make months_between return 0 for an unreadable date so rows already saved still render.

### [medium] Compare mortgage offers: a blank fee gives a 1000 % IRR and is named the best offer; a blank fixation drops the offer without a word

- Where: `dashboard/tabs/what_if.py:328`
- Reproduced: yes; not double-checked
- When: Add a third bank's offer and fill in only rate, fixation, term and LTV, with fees left blank; or leave 'Fixed for' blank for a loan with no reset.
- Effect: The caption says 'Best over the hold: Offer C (IRR 1000.00 %)' for the dearest offer, with its other figures empty. The offer with no fixation is missing from the comparison and nothing says so.
- Cause: A row added in st.data_editor has NaN in every number cell left blank. NaN is truthy, so float(nan or 0) stays NaN and goes into project_irr as loan_fees. Every comparison in irr()'s bisection is then False, so it runs to its upper limit, 10.0. For 'Fixed for (years)', int(nan) raises ValueError and the row is skipped by continue.
- Suggested fix: Read each cell through a helper that turns None and NaN into the default (0 for fees, monthly costs and fixation; None for the rate after). Name any row skipped for a missing rate, term or LTV. Make irr() return None when a flow is not finite.

### [medium] Owning 2+ flats raises a saved loan share below 70 % up to 70 %

- Where: `engine/financial.py:714`
- Reproduced: yes; not double-checked
- When: YOUR SITUATION with 'Loan share of the price' at 50 % (or 60 %, or LTV_RATIO in .env) and 'Residential properties you own' at 2 or more, since 1 Oct 2026.
- Effect: Every Slovak score, surplus, IRR, stress test and alert is worked out on a 70 % loan you did not ask for. On a EUR 120,000 flat the loan is EUR 84,000 instead of 60,000, and the surplus shows -106 instead of +18 a month, so a flat that pays for itself is flagged cash-flow negative.
- Cause: default_ltv() returns ltv_investor instead of min(ltv, ltv_investor) when the investor cap applies. The cap is a maximum, but it replaces your own lower LTV_RATIO.
- Suggested fix: return min(ltv, ltv_investor) when the cap applies. In what_if.py line 111 use the same minimum for the slider's starting value, and compare with the regulator's cap, not the user's own LTV, before warning 'a bank won't lend this'. In sidebar.py line 382 show the '3rd+ property' note only when the cap is what lowered the LTV.

### [medium] WHAT-IF and the PDF memo's IRR ignore the real building fee you entered

- Where: `dashboard/tabs/what_if.py:159`
- Reproduced: yes; not double-checked
- When: Enter the správca's fee in DEAL PIPELINE, Building facts (EUR 180 where the band says 60), then open that flat in WHAT-IF or export its memo.
- Effect: The same flat costs EUR 155 a month on its card and EUR 58 in WHAT-IF at identical inputs. In the same fee case, the personal IRR stored for the card is 8.96 % and the memo's calculation gives 12.43 %. The offer decision is made on the rosier figure.
- Cause: The scorer passes hoa_override (building_facts.hoa_monthly) to analyse() and deal_extras(). WHAT-IF builds fin and irr_kw without it, and modules/memo.py (kw, about line 328) calls project_irr without it, so both fall back to the size-band estimate.
- Suggested fix: In WHAT-IF pass hoa_override (from get_building_facts, or the row's hoa_monthly when size and market are unchanged) into fin and irr_kw. In the memo add hoa_override=l.get('hoa_monthly') to kw.

### [medium] PORTFOLIO keeps charging the old loan payment after a fixation ends, and after the loan is repaid

- Where: `engine/portfolio.py:76`
- Reproduced: yes; not double-checked
- When: A flat with 'Rate fixed for' and 'Rate after the fixation' filled in, once the fixation has passed; or a loan past its term.
- Effect: Example: EUR 96,000 at 1.2 %, reset to 4.5 % after 5 years. The tab shows EUR 370.56 a month where the bank takes EUR 499.99, so yearly cash flow is EUR 1,553 too high (+1,092 shown, about -460 real). A repaid loan still costs EUR 7,000 a year on screen.
- Cause: payment = calc_mortgage(principal, rate, years) always uses the original rate and full term. balance_after() applies the reset, but the payment and the coming year's interest (line 92) do not, and the payment never becomes 0 when the balance does. A loan entered without a term also shows balance 0, so equity equals the full value.
- Suggested fix: Take the last twelve months' payments and interest from one monthly schedule that includes the reset, and stops at the end of the term. Require a term when a loan amount is entered.

### [medium] The Czech short let is taxed without deducting mortgage interest while the long let beside it deducts it, which can reverse the verdict

- Where: `engine/short_let.py:130`
- Reproduced: yes; not double-checked
- When: The Short let toggle on any financed flat in Praha 1 or 2.
- Effect: Praha 2, 50 m2, 8.5M Kc: tax shows 3,099 Kc a month although deductible interest (324,997 a year) exceeds the taxed base (247,935). The short let shows -19,012 against the long let's -16,204. Without that tax it is -15,912, so it wins instead of losing.
- Cause: scenario() taxes max(net*12, 0) directly instead of using financial.personal_rental_base(). Czech actual expenses with interest, the 30 % flat rate and PERSONAL_INTEREST_DEDUCTIBLE are all left out, although the module says tax 'is worked out the same way'.
- Suggested fix: Work the base out with personal_rental_base(rules, noi_annual, rent_annual=gross, expenses_annual, interest_annual), with the interest from first_year_amortization on the row's loan, rate and term.

### [medium] When the s.r.o. is recommended, the offer comparison shows the wrong payment and drops the company-loan premium after the fixation

- Where: `engine/financial.py:1296`
- Reproduced: yes; not double-checked
- When: WHAT-IF recommends the s.r.o. (for example EUR 80,000 other income and Bratislava I at EUR 200,000) and Compare mortgage offers is on.
- Effect: A 4 % offer resetting to 5 % is modelled as 5 % throughout, so the rate rise costs nothing: the IRR reads 5.62 % instead of 4.76 % and profit is EUR 5,248 too high. The payment shown (506.72, then 555.69) is not the one in the cash flow (491.06, then 491.06). Cash flow appears to improve after the rate rises.
- Cause: project_irr() turns ltv and rate into the company's terms (rate + premium, capped LTV) but passes reset_rate to loan_schedule unchanged. compare_offers() (what_if.py 334-346) shows payments worked out at the personal rate and LTV, beside an IRR and cash flow worked out on the company loan.
- Suggested fix: In project_irr, for the s.r.o., add the same premium to reset_rate when it is set. In compare_offers, pass the offer through sro_financing before building loan, sched and Payment when ctx['structure'] is 'SRO'.

### [medium] A container running over New Year stays in tax year 2026: 2027 property-tax rates are not charged and the sidebar warning never appears

- Where: `config.py:225`
- Reproduced: yes; not double-checked
- When: 1 January 2027, ten days away, with containers started in December and not restarted.
- Effect: README promises that a new rate is 'charged from that year' and that the sidebar warns. Instead the stored 2027 ordinances are ignored, even after UPDATE TAX RATES and RESCORE ALL, and the sidebar still says 'Tax rules 2026' with no warning. If only one of the two containers is restarted, they use different years and re-queue each other's scores wherever a rate changed. The yearly banner still warns about the income-tax table, but not about property tax or a restart.
- Cause: TAX_YEAR = ... or date.today().year is worked out once at import. The dashboard and scheduler containers run for weeks (restart: unless-stopped), so tax_rules() and property_tax_sk/_cz._year() keep saying 2026, and 'stale' stays False.
- Suggested fix: Add config.current_tax_year(), returning the .env override or date.today().year on each call, and use it in tax_rules(), markets.tax_rules(), both _year() functions and the tax-rates tab. Tests set config.TAX_YEAR, so keep that name as the override.

### [medium] PORTFOLIO's tax estimate leaves out rules the scoring engine applies, and taxes each flat as if it were the only one

- Where: `engine/portfolio.py:95`
- Reproduced: yes; not double-checked
- When: Any flat held by an s.r.o.; a Czech flat with no loan or a small one; PERSONAL_INTEREST_DEDUCTIBLE=1; or more than one flat.
- Effect: s.r.o. flat without a loan: EUR 1,095 tax shown, 606 under the engine's own rules. Loan-free Praha flat: 42,660 Kc shown, 31,500 due. Three Slovak flats: EUR 190 too little. The error carries into cash flow and its total.
- Cause: flat_numbers() has its own tax formula. For an s.r.o. it omits depreciation (SRO_DEPRECIATION is on by default). For a Czech person it ignores the 30 % flat-rate expenses the engine takes when larger. For a Slovak person it ignores PERSONAL_INTEREST_DEDUCTIBLE=1. The EUR 500 exemption and the company minimum tax are applied once per flat, not once per taxpayer or company.
- Suggested fix: Use financial.personal_rental_base() and sro_depreciation() in flat_numbers(). Work the tax out once per market and structure over all flats, then share it out by taxable income.

### [medium] BACKTEST counts a flat as gone after 3 unseen days, so one portal failing for 4 days turns all its flats into sales

- Where: `engine/backtest.py:140`
- Reproduced: yes; not double-checked
- When: One portal blocked or down for 3+ days while another works, or a flat that slips past the scraped result pages.
- Effect: The tab's main question, 'does GREEN mean cheap?', gets a false answer: 100 % of GREEN flats 'gone' when their portal was simply not read. 'Last asking of flats that left' fills with flats still for sale. The caption says 'most are sold'.
- Cause: outcomes() and asking_vs() use is_gone(): unseen for 3 days against the newest sighting in the whole market. days_on_market() was moved to retired flats only, and the 21-day retirement works per portal. This table still counts flats beyond the 10 result pages, or on a portal that did not answer, as gone.
- Suggested fix: Count only is_active = 0 as gone in outcomes() and asking_vs(), as days_on_market() does, and leave merely unseen flats out. If the 3-day signal stays, compare with the newest sighting of the flat's own portal.

### [low] Typing a rent of 0 in WHAT-IF still models the estimated rent

- Where: `dashboard/tabs/what_if.py:159`
- Reproduced: yes; not double-checked
- When: Set Rent/mo (override) to 0 to see what an empty flat costs.
- Effect: The table shows EUR 720 rent and a normal surplus for a flat you said is empty, so the vacancy test silently does nothing.
- Cause: fin passes rent_override=wi_rent or None, so 0 becomes None and analyse() estimates a rent. The engine treats 0 as a real figure ('a year empty'), but this caller undoes that. The re-estimate also ignores live comps and the parking, furnishing and balcony premiums.
- Suggested fix: Pass rent_override=float(wi_rent). The early return for 'no estimate and no rent' stays.

### [low] A short let that never beats the long let is shown as beating it from 100 % of nights booked

- Where: `engine/short_let.py:148`
- Reproduced: yes; not double-checked
- When: Larger flats in the areas, since the nightly rate does not depend on size: 130 m2 in Bratislava I or Praha 2, 150 m2 in Praha 1.
- Effect: The card says 'Beats the long let from 100% of nights booked' when even a fully booked year loses, by about 29,700 Kc a month in the Praha 1 example.
- Cause: The bisection starts with hi=1.0 and returns hi without checking that month(1.0) reaches the long let's surplus.
- Suggested fix: Return break_even_occupancy=None when month(1.0)[0] < long_let and show 'never, even fully booked' in building_view.py.

### [low] The s.r.o. IRR drops the sale year's operating loss instead of setting it against the gain

- Where: `engine/financial.py:1331`
- Reproduced: yes; not double-checked
- When: Any s.r.o. projection where interest, running cost and depreciation exceed net rent in the sale year; that happens at default terms (EUR 120,000 flat in Nitra, 10-year hold).
- Effect: Exit tax is about EUR 424 too high and the s.r.o. IRR shows 2.85 % instead of 2.91 %, on the card, in the memo and in WHAT-IF. It always works against the s.r.o.
- Cause: op_taxable_s is floored at 0 before the sale's gain is added (line 1347), although the comment says operating cash flow and sale are 'taxed together'. A company has one yearly tax base.
- Suggested fix: Keep the unfloored operating result and pass op_result + gain_s to calc_tax_sro in the exit year, which floors it itself. Bump SCORING_MODEL_VERSION.

### [low] Villages whose name starts with a town's (Trnavá Hora, Modra nad Cirochou) get that town's rent

- Where: `engine/financial.py:595`
- Reproduced: yes; not double-checked
- When: A listing in Trnavá Hora, Trnava pri Laborci, Modra nad Cirochou or Nitra nad Ipľom.
- Effect: Trnavá Hora is priced at Trnava's EUR 10/m2 instead of its kraj's 6.00 (rent +67 %), with no fallback warning, while the same score uses the right kraj's median and property tax. Yield, surplus and grade are inflated. Few listings are affected.
- Cause: match_rent_key() accepts a town key as whole words anywhere, without the longer-name guard that regional_prices and property_tax_sk use (_CITY_TAIL).
- Suggested fix: Match town keys with rp._has_place(key, folded, rp._CITY_TAIL), as property_tax_sk.rate_source does, so these reach the kraj fallback and its warning.

### [low] The building card reads '1.200 Kč' as 1.2 Kč and calls a brick flat with solar or hob panels a panel block

- Where: `engine/building.py:47`
- Reproduced: yes; not double-checked
- When: Ad text such as 'fond oprav 1.200 Kč', 'indukčný panel' or 'solárne panely'.
- Effect: The card shows a fund payment of 1 Kč a month. A brick flat is labelled 'panel' and can carry the warning 'A panel block that isn't insulated: high heating bills'. Display only; no score uses it.
- Cause: _num() treats a dot as a decimal point, though Czech and Slovak ads also use it for thousands. _PANEL_RE matches any word starting with 'panel' and is tested before brick.
- Suggested fix: Treat a dot followed by exactly three digits as a thousands separator. Match panelák, panelový/á/é and 'panel' only next to dom, byt or stavba, and test brick first.

## scheduler_ops

### [medium] A run that starts with no network goes through every step, and four offline attempts lose the whole day

- Where: `scheduler.py:324`
- Reproduced: yes; not double-checked
- When: The computer wakes and the missed 06:00 run fires before DNS is up, as on 9, 19, 20 and 21 December (P2). Or the computer is on without internet for about four hours.
- Effect: Each attempt makes hundreds of doomed Claude calls with SDK retries while holding the pipeline lock. After the fourth attempt the day's run never happens, even though the network came back at 12:30 in the test. After two offline attempts all six portals are flagged as quiet.
- Cause: Nothing checks for a network before a run. When all portals fail, _run_steps and _run_market_steps still run rent comps, LV checks, both Claude steps, Location IQ and risk. When the Message Batch can't be created, ask_json_many asks one by one. Each offline attempt also counts towards MAX_ATTEMPTS (4) and is written to portal_runs as a failure of every portal.
- Suggested fix: Before a scheduled run, wait a few minutes for DNS to resolve any portal host. If it stays offline, record 'no internet' with a retry in 10 minutes and don't count the attempt or write portal_runs. When no portal was read, skip the network steps. In ask_json_many, stop after a few connection errors in a row.

### [medium] The same flat is announced as a new deal again whenever its portal copies change

- Where: `modules/alerts.py:136`
- Reproduced: yes; not double-checked
- When: A flat is announced from Nehnutelnosti, the next day Topreality lists it, and later a Bazos copy is a little cheaper. Agencies post on several portals days apart.
- Effect: Repeated 'new deal' Telegram messages for a flat already announced, although README says each flat is announced once whichever portals list it. A real price cut on a known deal arrives as a new deal with no cut shown.
- Cause: _deal_key is 'group:<primary id>' for a grouped flat and the listing id otherwise. mark_duplicates rebuilds the groups on every run, and the primary changes when a second portal lists the flat, a copy becomes the cheapest or a deed is verified. Each change gives a key that sent_alerts doesn't know. follow_ups looks up the same key, so the turned-GREEN and price-cut follow-ups are lost too.
- Suggested fix: Record every member's listing id when a deal is sent. Treat a flat as told when any member id, or the old 'group:<member id>' key, is in sent_alerts. Use the earliest sent_at among them, and do the same for deal-green and deal-cut.

### [medium] On a busy day the failure notice and tracked price cuts are cut from the Telegram message but recorded as sent

- Where: `modules/alerts.py:387`
- Reproduced: yes; not double-checked
- When: Ten or more new deals with ordinary Nehnutelnosti links plus five or six price cuts on tracked flats, on a day a market's run failed for good.
- Effect: The owner is never told that a run failed, or that a tracked flat was cut. The message ends with '...more on the dashboard.' and the next run says 'nothing new'.
- Cause: build_message stops at MESSAGE_MAX (3,900 characters of raw HTML, links included) and drops the remaining lines. _run_news then marks every item as sent, shown or not. The last section, 'Needs a look', holds the failed runs and is the first to go. Telegram counts the text after the tags are parsed, so the message was only 1,687 characters by its own count.
- Suggested fix: Send further messages, split between whole lines, until everything within the section caps has gone. Mark each part's items after that part is accepted. Put 'Needs a look' first and measure the length without tags.

### [medium] The first good run after three weeks without one retires every flat it doesn't see that day

- Where: `scheduler.py:380`
- Reproduced: yes; not double-checked
- When: A portal is blocked for more than 21 days and then answers, or the computer is off for over three weeks. The first run reads ten result pages.
- Effect: Flats still for sale vanish from the dashboard in one run. A flat in a deal stage triggers a false 'Gone from the portals: sold or withdrawn?' message.
- Cause: Housekeeping checks only that the portal returned listings in this run. deactivate_stale_listings then compares last_seen_at with now minus 21 days, although nothing could have been seen in the gap. The runs that failed are already recorded in portal_runs, but the check doesn't use them.
- Suggested fix: Retire a portal's listing only when the portal also had good runs across the unseen period, for example at least a few days with listings in portal_runs since last_seen_at. Otherwise start the 21 days at the portal's first good run after the gap.

### [medium] Right after the computer wakes, a running pipeline looks dead and its lock can be taken, so two runs work at once

- Where: `database/pipeline.py:32`
- Reproduced: yes; not double-checked
- When: A run is in progress and the computer sleeps for more than five minutes, which P2 shows is common. The owner opens the laptop and clicks a pipeline button within about 30 seconds, or the 06:00 job is polling for a dashboard job's lock every 15 seconds.
- Effect: The page falsely says the scheduler stopped mid-run. A click then starts a second full run beside the first, so portals are scraped and Claude is paid twice, and both write the same status files.
- Cause: Staleness is wall-clock age over 300 seconds. After a sleep the live holder's last heartbeat is as old as the sleep until its thread beats again, up to 30 seconds later. try_lock_pipeline takes the lock at once in that window. The original holder only logs 'Pipeline lock lost', stops its heartbeat and carries on.
- Suggested fix: When a row looks stale, note its heartbeat, wait a little over HEARTBEAT_S and take the lock only if the heartbeat hasn't moved. Have the button say it is checking. Let a run that lost its lock stop before its next step.

### [medium] A failed DNS lookup counts as the portal blocking you, so the next six hours of reads go through paid ScraperAPI

- Where: `scraper/_http.py:159`
- Reproduced: yes; not double-checked
- When: SCRAPER_API_KEY is set in the default 'fallback' mode, and a run starts with no DNS after waking, as in P2. The hourly retry then runs with the network back.
- Effect: The retry reads every portal and detail page through ScraperAPI and uses up credits, although the direct connection works. The log blames the portal.
- Cause: get() and make_session() treat every requests.ConnectionError as the site turning the direct read away and call _remember_blocked. A name-resolution failure or an unreachable network is the computer's own problem. The route is remembered for ROUTE_TTL_S (6 hours) in the scheduler's long-lived process. This came in with EF4 (4c829575).
- Suggested fix: Don't remember a host as blocked, or fall back, when the cause is a NameResolutionError, socket.gaierror or 'network is unreachable'. Raise it as a plain network error.

### [medium] One failed poll of a Claude batch asks every question again at full price and leaves the batch running

- Where: `modules/llm_enrichment.py:197`
- Reproduced: yes; not double-checked
- When: The computer sleeps, or the Wi-Fi drops, while the daily run waits for a batch. The first poll after waking fails because the network isn't up yet.
- Effect: The batch is still billed at half price and every read is billed again at full price, about three times the planned cost. If the network is still down, every single call fails as well.
- Cause: The try block covers create, polling and reading the results. Any exception while polling, such as a connection error, goes to _ask_each(requests) for the whole list. The batch is not cancelled and its answers are never read. It came in with EF3 (5f528e5).
- Suggested fix: Once the batch exists, keep polling through connection errors until the deadline. If it must be given up, cancel it, read whatever it answered and ask only the rest one by one.

### [medium] The secret part of HEALTHCHECK_URL is written to the log when a ping fails

- Where: `modules/redact.py:40`
- Reproduced: yes; not double-checked
- When: HEALTHCHECK_URL is set and a run starts or ends with DNS down, as in P2.
- Effect: The ping address lands in logs/scheduler.log. Whoever has it can report runs that never happened, which is the reason redact.py gives for treating it as a secret.
- Cause: redact() masks the whole HEALTHCHECK_URL value. A requests connection error prints the host and the path separately ('host='hc-ping.com' ... with url: /<uuid>/start'), so the full value never appears in the text and nothing is masked. heartbeat.ping logs that error text.
- Suggested fix: In secret_values(), add the path of a secret whose value is a URL, without the leading slash, when it is at least MIN_LEN long. In heartbeat.ping, log only the exception's type.

### [low] A run that failed for good while offline is never reported

- Where: `modules/alerts.py:282`
- Reproduced: yes; not double-checked
- When: The network is down for all four attempts, so the Telegram message fails too. The next morning's run works.
- Effect: The owner is never told a day was missed. README promises that an alert Telegram didn't take goes out with the next run.
- Cause: problems() reads only the current status file. If Telegram couldn't be reached when the last attempt failed, the next run overwrites that file with 'running' and then 'ok', so the failure is gone before anything can be sent.
- Suggested fix: When a send fails, keep the unsent issue lines in the database, for example in a pending table, and add them to the next message.

### [low] The startup catch-up runs both markets again after waiting out a RUN EVERYTHING that already ran them

- Where: `scheduler.py:849`
- Reproduced: yes; not double-checked
- When: The scheduler container or process restarts while the dashboard's RUN EVERYTHING is running, and no run has succeeded yet that day.
- Effect: A second full run straight after the first: every portal is scraped again. If the rerun is blocked, 'FAILED' replaces the good result on the page although nothing is owed.
- Cause: The check that skips a market already run while waiting for the lock works only when owed_at is passed. run_daily and retry_failed_run pass it. The startup catch-up (line 849) and _run_new_slot (line 778) don't.
- Suggested fix: Pass owed_at=now in the startup block and in _run_new_slot.

### [low] With a late digest day, the weekly digest is skipped when no run ends between that day and Sunday midnight

- Where: `modules/alerts.py:470`
- Reproduced: yes; not double-checked
- When: ALERT_DIGEST_DAY=6 (Sunday) and Sunday's run finishes after midnight because the computer slept, or the computer is off that day. The default, Monday, is not affected.
- Effect: No digest that week and nothing says so.
- Cause: digest_key returns None whenever the local weekday is before ALERT_DIGEST_DAY. Once Monday comes, the previous week's digest is no longer due, although config.py and README say it goes with the first run on or after that day.
- Suggested fix: Work out the most recent digest day at or before now and key the digest on that date. It is due until it has been sent.

### [low] The dashboard keeps showing an ARAD key error after the key is removed

- Where: `modules/market_rates.py:205`
- Reproduced: yes; not double-checked
- When: ARAD refused the key with HTTP 400, as it does today, and the owner blanks CZ_ARAD_API_KEY. It stays until the Slovak rate is next fetched, up to seven days later.
- Effect: YOUR SITUATION still says 'The last attempt failed: ... copy the key again' although no attempt was made.
- Cause: refresh() drops the stored error from its copy in memory. fetch_cz then returns None because there is no key, and 'continue' leaves 'fetched' False, so the file isn't written and the old error stays.
- Suggested fix: Set fetched = True when errors.pop(market, None) removed something.

### [low] The Mac launcher's .venv folder is copied into the Docker image

- Where: `.dockerignore:7`
- Reproduced: yes; not double-checked
- When: The owner has used both the Mac start file and Docker from the same folder, which P11 suggests, and runs docker compose up -d --build.
- Effect: Every build sends the whole Mac virtual environment and stores its unusable files in the image twice. Builds are slower and take more disk. The patterns were checked by script; no image was built.
- Cause: .dockerignore lists data, logs, backups and caches but not .venv, which Start MFC PROPERTY.command creates in the same folder. 'COPY . .' takes it, and the later chown -R writes it into a second layer.
- Suggested fix: Add .venv/, venv/ and env/ to .dockerignore.

## prices_rents

### [high] Czech flats outside the okres capitals have no price benchmark, and iDNES's stated okres is thrown away

- Where: `engine/regional_prices_cz.py:183`
- Reproduced: yes; not double-checked
- When: Any iDNES, Bazos.cz or Bezrealitky flat in a town that does not name its okres: Litvinov, Havirov (68 674 people), Trinec, Otrokovice, Orlova, Kralupy nad Vltavou. 65% of the population outside Prague lives in such municipalities.
- Effect: The flat is WHITE at any price, with no market discount and no max offer, so a real bargain never reaches GREEN or YELLOW or an alert. The card says 'No regional median for this district'. The price floor and ceiling also fall back to the loose national bounds.
- Cause: okres_for_district only recognises the 76 okres names and their towns; there is no municipality-to-okres lookup as Slovakia has. scraper/idnes.py:75 split_place also drops the 'okres ...' part iDNES prints on each card, though okres_for_district would honour it. Bazos and Bezrealitky give only the town.
- Suggested fix: Resolve a municipality by whole, longest name to its okres with the list already shipped in engine/property_tax_cz_data.json ('municipalities': name, okres, population). Leave a shared name unresolved unless the okres is given. Keep the okres from iDNES ('Litvínov - Janov, okres Most'). If the okres is kept, also fix rent_cz.match_rent_key to look at the town part first: today 'Otrokovice, Zlín' takes Zlín's 287 Kč instead of the town's own 214, and 'Litovel, Olomouc' 296 instead of 196 (okres_rent.py). The requeue for missing benchmarks then redoes old scores.

### [high] A Slovak village with 'okres Nitra' in its address is judged against Nitra city's median and comes out GREEN

- Where: `scraper/nehnutelnosti.py:1117`
- Reproduced: yes; not double-checked
- When: A nehnutelnosti or topreality detail address of the form 'street, village, okres Nitra'. The same village without the okres part gets the kraj median.
- Effect: False GREEN: at 1 700 EUR/m2 the village flat shows 31% under market (benchmark 2 467), while its kraj median is 1 627, so it is above market. Benchmarks are 41% too high around Banská Bystrica, 30% around Trnava. Rent is also the city's (Nitra 8.5 against 6.35 for the kraj), so cash flow and max offers are overstated.
- Cause: _detail_district reduces 'Ivanka pri Nitre, okres Nitra' to 'Nitra', which median_source and match_rent_key read as the city. An okres and its city are the same string from then on. For okresy whose town has no city median this gives the kraj figure, but Nitra, Trnava, Žilina, Banská Bystrica, Trenčín, Prešov, Poprad and Liptovský Mikuláš have a city median well above the kraj's.
- Suggested fix: When the address names a municipality different from the okres town, store it with its okres ('Ivanka pri Nitre, okres Nitra'), and let median_source and match_rent_key treat 'okres X' as the okres, not the city: kraj median and kraj rent (Bratislavský kraj keeps its okres-town rule). tests/test_audit4_scrapers_sk.py pins the stored district only for okresy without a city median and would need its expectation adjusted. Re-derive districts of stored rows from address_raw.

### [high] 'Ostrava 700 30' is read as the street 'ostrava', so different Bazoš.cz flats merge and real copies do not

- Where: `engine/duplicates.py:97`
- Reproduced: yes; not double-checked
- When: Any two Bazoš.cz flats in one town (Ostrava, Plzeň, Kladno, Liberec and so on) within 1 m2 and 3% of price: the 'same street' counts as evidence, so the exact-size rule is skipped. A Bazoš copy against a Bezrealitky or iDNES copy that names its street always contradicts it.
- Effect: Hide portal copies is on by default, so one of two different flats disappears from the list, and a failed title deed on one puts 'A COPY FAILED LV' on the other. The genuine cross-portal copy of a Bazoš flat is never merged and never inherits the failed-LV warning.
- Cause: _STREET_RE takes any word followed by a number as a street and house number. scraper/bazos_cz.py stores address_raw as town plus postcode ('Ostrava 700 30'); only praha, brno, bratislava and kosice are in _NOT_A_STREET. 'Plzeň 3 - Skvrňany' gives the street 'plzen' the same way.
- Suggested fix: In _street, strip postcodes (\d{3} ?\d{2}) before matching, and refuse a name that is the listing's own town: compare with the folded district and its town key, not a fixed list of four cities.

### [medium] Flats in different named parts of one city, or in different villages of one okres, are merged as one flat

- Where: `engine/duplicates.py:163`
- Reproduced: yes; not double-checked
- When: Two flats of the same whole-number size and near-equal price in two parts of Brno, Ostrava or Žilina, with no floor, pin or house number on one of them. A street without a number ('Novolíšeňská, Brno - Líšeň') is not recognised as a street either.
- Effect: A different flat is hidden by the default 'Hide portal copies' filter and may carry another flat's failed-LV flag.
- Cause: _location_key reduces the district to its rent key. Only Prague's districts and Bratislava's okresy are kept apart; 'Brno - Líšeň' and 'Brno - Bystrc' both become 'brno', 'Žilina - Vlčince' and 'Žilina - Solinky' both 'žilina'. Villages stored as 'Nitra' (see sk-village-judged-against-okres-city-median) also share a key though address_raw names them. contradict() compares neither the city part nor the village.
- Suggested fix: In contradict(), return True when both rows name a city part (the text after ' - ', a Brno district, or a Slovak municipality in address_raw) and the two differ. An unnamed part should stay compatible with any.

### [medium] Live rents that drift by less than 2% per rebuild never reach already scored flats, however far they move

- Where: `engine/rent_comps.py:388`
- Reproduced: yes; not double-checked
- When: The pipeline rebuilds the comps on every run from a 60-day window, so rates normally move by well under 2% at a time.
- Effect: Estimated rent, monthly surplus, yield and the cash-flow-negative badge stay at old values while a new flat next door is scored on the current rent. In the simulation of 15 rebuilds at 1.8% each, the stored rent was 18% (SK) and 23% (CZ) behind. It lasts until something else redoes the score, such as a price change or a new mortgage rate.
- Cause: rebuild_rent_comps compares the new rate with the rate stored by the previous rebuild, then overwrites it. A slow move never reaches RESCORE_THRESHOLD, and no requeue rule compares a score's stored rent with the rent the engine gives now. rent_comps_cz.py:258 has the same logic.
- Suggested fix: Add a requeue step in run_scoring that recomputes get_rent_estimate with today's rates, rooms and premiums for each scored row and drops the score when estimated_rent_eur differs by 2% or more. That also fixes score-keeps-old-districts-rent and room-type-rate-compared-with-wrong-base.

### [medium] A listing whose district is corrected keeps the old district's rent when both share a median

- Where: `database/listings.py:704`
- Reproduced: yes; not double-checked
- When: A detail page refines the district a card gave: 'Košice' to 'Košice I', 'Praha' to 'Praha 7 - Holešovice' (while Prague's district factor is not known), 'Levice' to 'Komárno'.
- Effect: The rent and every cash-flow figure are the old place's. For Košice to Košice I, 630 EUR stays where the engine now gives 810 EUR (22% low); the card also names the wrong rent key.
- Cause: upsert_listing drops the score on a district change only when the old district was blank. The later requeue compares class, max offers and property tax, not the rent, so a move within one benchmark goes unnoticed.
- Suggested fix: In upsert_listing drop the score whenever a non-empty new district differs from the stored one. Alternatively requeue scores whose stored rent_key no longer equals match_rent_key(district).

### [medium] Villages whose name contains another town's name get that town's median and rent

- Where: `engine/regional_prices.py:452`
- Reproduced: yes; not double-checked
- When: A listing in Borský Svätý Jur, Slovenské Nové Mesto, Slanské Nové Mesto, Trnavá Hora, Martinček, Trnava pri Laborci, Modra nad Cirochou, Mníšek nad Popradom and similar, given without its okres (Bazoš gives town and postcode).
- Effect: False GREEN: Borský Svätý Jur at its own kraj's price shows 28% under market; Slovenské Nové Mesto (okres Trebišov) is judged as Bratislava-Nové Mesto, with 13 EUR/m2 rent against 6 in its kraj. Trnavá Hora gets Trnava's 10 EUR/m2 against 6 in its kraj.
- Cause: _has_place blocks only a following 'nad/pri/pod/na', not a word in front, and the hand-made tables are tried before the municipality list. 'Borský Svätý Jur' matches 'svätý jur' (Pezinok) and 'Slovenské Nové Mesto' matches 'nové mesto' (Bratislava). match_rent_key (engine/financial.py:595) has no tail guard at all, and its city anchors at line 611 are plain substrings.
- Suggested fix: Look the string up in the municipality list first: when the longest municipality name in it is longer than the matched table key and contains it, use that municipality's okres and kraj. Do the same in match_rent_key and make the city anchors whole-word. Add these names to the scraper's place list so _detail_district does not return 'Nové Mesto, Bratislava'.

### [medium] Slovak municipalities with a hyphen in their name find no okres, or the wrong one

- Where: `engine/regional_prices.py:397`
- Reproduced: yes; not double-checked
- When: A flat in Šaštín-Stráže (a town), Hodruša-Hámre, Cabaj-Čápor, Výčapy-Opatovce, Chocholná-Velčice, Nedožery-Brezany and similar, given without its okres.
- Effect: No benchmark, so WHITE at any price, and the national 6.50 EUR/m2 rent. Výčapy-Opatovce (okres Nitra) and Chocholná-Velčice (okres Trenčín) take another kraj's median. This is what the 12 Nov finding 10 set out to end.
- Cause: municipality_okres replaces hyphens in the district by spaces, but the index keys (line 381) keep them, so 'sastin straze' is never equal to 'sastin-straze'. A part of the name that is a village of its own is then matched instead. Folding also makes different names equal (Lazany/Lažany, Brezany/Brežany, Sklabiná/Sklabiňa, Janovce/Jánovce) and the last one overwrites the first instead of being ambiguous.
- Suggested fix: Normalise the index keys the same way (hyphen to space), and when two names fold to one key, merge their okres lists so the existing ambiguity rule applies. Prefer an exact match with diacritics.

### [medium] Horní Benešov, Dolní Benešov, Starý Jičín, Výškov and others are judged against another okres

- Where: `engine/regional_prices_cz.py:183`
- Reproduced: yes; not double-checked
- When: An iDNES, Bazoš or Bezrealitky flat in one of eleven such municipalities, for example Horní Benešov (2 205 people), Dolní Benešov (3 869), Starý Jičín (2 987).
- Effect: Horní Benešov is measured against 61 395 Kč/m2 instead of its okres's 36 921, so a flat at the local price shows 40% under market and is GREEN. Dolní Benešov, Starý Jičín and Uhelná Příbram come out YELLOW at their own market price.
- Cause: _town_pattern only guards against words after the town's name. An adjective in front is ignored, so 'Horní Benešov' (okres Bruntál) matches Benešov near Prague. 'Výškov' (okres Louny) folds to the same letters as 'Vyškov'.
- Suggested fix: The municipality lookup proposed in cz-towns-without-okres-name-have-no-benchmark, tried before the okres-town patterns with the longest whole name winning, resolves these too. Compare with diacritics first for Výškov/Vyškov.

### [medium] A Bazoš.sk sale in a village takes the district of a city the ad only mentions

- Where: `scraper/bazos.py:129`
- Reproduced: yes; not double-checked
- When: A village on Bazoš whose ad says 'dostupnosť do Nitry, autobus Nitra každých 20 min' or 'Bratislava 15 min. autom'.
- Effect: District and address_raw become 'Nitra', so the flat is judged and rented as a city flat, and it is GREEN at 1 700 EUR/m2 where the kraj median is 1 627. The real village is lost from address_raw, so geocoding goes to the city too.
- Cause: When the card's own location ('Lužianky 951 41') is not a known name, the code searches the whole card text for any known town. scraper/rentals.py build_rental was corrected not to do this (L509), the sale scraper was not.
- Suggested fix: When the location field names a place (rentals._names_a_place), use it as the district without its postcode, and accept only the title as a source for a known town, as build_rental does. Keep the text search for cards with no location.

### [medium] 'Days to let' measures how long an ad stays on the first five result pages, not how long it takes to let

- Where: `engine/rent_comps.py:248`
- Reproduced: yes; not double-checked
- When: Every normal run: scheduler.py:344 calls rentals(max_pages=5).
- Effect: The RENT COMPS table and each card's rent note ('ads stay up ~N days') show a figure close to 1 day when ads really stay for weeks. That reads as very fast letting and suggests almost no vacancy.
- Cause: time_to_let treats an ad as let once it has not been seen for 5 days. The scraper reads only the newest 5 pages (100 Bazoš ads for all Slovakia) and never re-checks an older ad, so an ad is 'gone' as soon as newer ones push it down.
- Suggested fix: Count an ad as gone only after its own page has been re-read and is gone, for instance a small daily batch of the oldest unseen ads. Until then drop the column and the 'ads stay up' text.

### [low] 'Košice - okolie' gets Košice II's rent, 12.0 instead of 7.5 EUR/m2

- Where: `engine/financial.py:611`
- Reproduced: yes; not double-checked
- When: An address ending in 'okres Košice - okolie' or 'Košice – okolie', which keeps that spelling as the district.
- Effect: Rent and cash flow for villages around Košice are 60% too high.
- Cause: The key pattern for 'košice-okolie' needs the plain hyphen. Written with spaces or an en dash it falls to the 'košice' city anchor, which returns Košice II. The median lookup accepts those spellings (_CITY_TAIL), the rent lookup does not.
- Suggested fix: Normalise '\s*[-–]?\s*okolie' to '-okolie' at the start of match_rent_key.

### [low] When a flat type first gets its own rent rate, the rescore check compares it with the wrong previous rate

- Where: `engine/rent_comps.py:385`
- Reproduced: yes; not double-checked
- When: The sixth comp of a flat type arrives and the new typed rate lies within 2% of the plain baseline.
- Effect: Scored flats of that type keep the old rent: 381 EUR stored against 303 EUR from the engine, 26% too high. Later rebuilds do not correct it because the typed rate then counts as unchanged.
- Cause: For a key such as 'žilina#r1' with no earlier typed rate, before is the published baseline of the district. The rate actually in use was the district's live rate times the rooms multiplier (1.15 for one room). The same happens in reverse when a type drops below 6 comps.
- Suggested fix: For a '#rN' key use (old or new district rate, else baseline) times _rooms_multiplier(N) as the fallback for before and after. The stored-rent requeue suggested in rent-drift-under-two-percent-never-rescored covers it as well.

### [low] A Slovak rent written '1.200 €' is stored as 200 €, and '650,-€' is not read at all

- Where: `scraper/rentals.py:60`
- Reproduced: yes; not double-checked
- When: A rental whose price is in the text rather than the price field: a Bazoš card marked 'Dohodou' or 'V texte', or a Topreality page without a JSON-LD price.
- Effect: A dear flat enters the comps as a very cheap one (200 € for 55 m2 is 3.64 EUR/m2 and passes the 3.0 minimum), which pulls the district's live rent down. '650,-€' ads are lost as comps.
- Cause: _AMOUNT_RE accepts only spaces as the thousands mark, so '1.200 €' matches from '200'. It has no ',-' form either. The Czech reader handles both.
- Suggested fix: Allow '.' as a thousands separator, forbid a match that starts after a digit and a dot ((?<![\d.,])), and allow an optional ',-' before the currency.

### [low] Flats abroad count as Czech listings 'waiting for a rent figure' for good

- Where: `modules/cashflow_runner.py:147`
- Reproduced: yes; not double-checked
- When: The flats in Bulgaria, Cyprus, Spain, Thailand and Germany seen in the live log (P3).
- Effect: The dashboard counts them under 'CZ waiting for a rent', and the RENT COMPS tab promises they will be scored once enough rentals there are read, which cannot happen. They also stay in the Pending count. On a Slovak portal such a flat would be scored with the 6.50 EUR/m2 default rent and Slovak taxes.
- Cause: Nothing tells a place abroad from a Czech town without a rent. From iDNES 'Nesebar, Bulharsko' the district is 'Bulharsko', from other portals 'Nesebar'; neither has a rent or a median, so analyse raises LookupError on every run. P3 answer: no median, no rent, no class, stays PENDING; no false GREEN was found for the places in the log.
- Suggested fix: Recognise a foreign country name in the address or district when a listing is saved and leave it out (or mark it abroad and inactive), which also ends the repeated geocoding. Deactivate the rows already stored.

## title_deeds

### [high] A Slovak part C entry that uses none of about ten generic words is never noticed, so court bans, seizures and enforcement notes come back as 'Clean title'

- Where: `modules/lv_screen.py:685`
- Reproduced: yes; not double-checked
- When: The flat's own Slovak LV is read and part C holds e.g. 'P 123/2022 - Uznesenie Okresného súdu o nariadení neodkladného opatrenia'. This is the current standard court order banning a transfer. The result stands whenever Claude is off or its call fails, as it did 461 times on the DNS-down days in the log; when Claude answers it may still catch the entry.
- Effect: The card shows a green 'LV CLEAN' for a flat whose sale a court has forbidden, that is seized in criminal proceedings, under enforcement, in an insolvent estate, or whose title is contested. This is the most expensive mistake the app can make.
- Cause: The safety net added in 905c427 (unrecognised_entries / _unknown_at) does not check that every part C entry is covered by a rule. It only looks for _GENERIC_BURDEN_RE words (pravo, zakaz, obmedzen, poznamk, konan, spor, najom, bremen). An entry worded with none of them is silently ignored. The rule list also lacks 'neodkladné opatrenie', which is what Slovak courts have ordered since July 2016 (CSP) in place of 'predbežné opatrenie', the only wording the rules know. 'Zabezpečovacie opatrenie', 'úpadok', 'výkon rozhodnutia' and 'zaistenie nároku/peňažných prostriedkov' are missing too.
- Suggested fix: 1) Add distress rules: (?:neodkladn|zabezpecovac)\w*\s+opatren, (?<!\w)upad(?:ok|ku|kom), vykon\w*\s+rozhodnut, and zaisten\w* of narok/prostriedk. Read 'zalozn\w* zmluv' and 'zaloh' (pledge) as a lien. 2) Make the net structural, as the Czech one is: after removing the heading, 'Bez zápisu/Bez tiarch', section labels and recognised entries' zones, any numbered entry, any register number ([VZP] n/yyyy) or any remaining sentence of real text in part C is an unknown entry, so UNVERIFIED. Keep tolerating what the REAL fixture in test_audit_nov12.py contains ('Iné údaje: 5 Žiadosť ...'). 3) Raise RULES_VERSION to 5 and extend the 'stored < 4' conditions in database/schema.py _rescreen_lv_passes to < 5, or stored PASS rows are not read again.

### [high] The second Slovak easement, pre-emption right or transfer ban within 400 characters is dropped unless a 'V/Z/P 12/2005' number stands between them, so a lifetime right behind a utility easement passes clean

- Where: `modules/lv_screen.py:473`
- Reproduced: yes; not double-checked
- When: Part C: '1 Vecné bremeno - právo uloženia inžinierskych sietí v prospech ZSE a.s. - č.z. 23/05  2 Vecné bremeno - právo doživotného užívania bytu v prospech Mária Nová - č.z. 55/05'. Two easements on one flat are ordinary, and the repository's own test texts use the 'č.z.' form.
- Effect: A flat with a sitting lifetime occupant, or with a private person's pre-emption right or transfer ban next to a town's or bank's, is shown as LV CLEAN with one harmless soft flag. The second right is never named anywhere.
- Cause: screen_lv skips a hit with the same label within _ENTRY_SPAN (400) characters unless entry_no_re matches in between. _ENTRY_NO_RE (line 232) accepts only '[vzp] -? digits/digits'. 'č.z. 23/05', 'VZ 23/05', 'V č. 23/05', 'Vz.: 23/05' and 'PVZ 23/05' do not match, and neither an ordinal ('2 Vecné bremeno') nor a new line counts as a separator. The absorbed_by rule (line 480) then also swallows the 'doživotné užívanie' hit. The entry kept is the first one, whose own text is a soft utility easement. The Czech screen splits entries at bullets and does not have this fault.
- Suggested fix: Dedupe an encumbrance only when it really is a back-reference: the text just before the second hit matches zmluv|zriaden|zodpovedaj and no new entry opens in between. Use _sk_next_entry (ordinal + capitalised type, line start, register number) and treat a hit written with a capital 'Vecné/Predkupné/Zákaz' after a sentence end as a new entry. End entry_end at the same boundary, and apply the same test to absorbed_by. Widen _ENTRY_NO_RE to 'VZ', 'PVZ', 'č.z.' and 'V č.'. Raise RULES_VERSION.

### [high] Notes printed under the owner in part B of a Slovak LV are never checked for unknown wording

- Where: `modules/lv_screen.py:711`
- Reproduced: yes; not double-checked
- When: Part B: 'Poznámka: P 123/2022 - Uznesenie OS Nitra o nariadení neodkladného opatrenia, vlastník je povinný zdržať sa prevodu nehnuteľnosti', part C 'Bez zápisu.' The same happens with 'prebieha konanie o vydržaní', a pending claim that the sale contract is void, and 'vlastník nesmie nehnuteľnosť scudziť ani zaťažiť'.
- Effect: A flat whose owner is under a court order, or whose title is being challenged, gets the green LV CLEAN. 'Read part C' does not show the note either, because it displays part C only.
- Cause: _unknown_at starts reading at part C's heading, so a 'Poznámka' or 'Iné údaje' in part B only counts if one of the rules names it. The code itself knows notes on ownership stand there (_TITLE_OR_NOTE_RE reads 'Poznámka' / 'Iné údaje' before part C), but the safety net skips them. debt_bot.check_flat_lv then says 'Clean title'.
- Suggested fix: In unrecognised_entries also read each part B note: from 'Poznámka' / 'Iné údaje' up to the next owner, 'Titul nadobudnutia' or part C. Report it unless it is empty ('Bez zápisu') or a rule covers it, and show those notes in part_c_marks / the card. Raise RULES_VERSION.

### [high] A Czech 'Zahájení výkonu zástavního práva' (the bank has started selling the flat) is read as an ordinary bank lien and passes as clean

- Where: `modules/lv_screen_cz.py:69`
- Reproduced: yes; not double-checked
- When: A pasted výpis whose part D holds 'o Zahájení výkonu zástavního práva / Oprávnění pro Komerční banka, a.s. / Povinnost k Jednotka ...'. This is the note the cadastre enters when a pledgee starts enforcing its lien, typical of exactly the distressed, under-priced flats this app looks for.
- Effect: The card says 'Clean title … 2 bank lien(s)' while the flat is on its way to an auction. A purchase or deposit may be worthless.
- Cause: The Czech _RULES have no equivalent of the Slovak 'výkon záložného práva' distress rule (lv_screen.py:84). The note matches the plain lien rule 'zastavn\w* prav\w*'; its beneficiary is a bank, so it is cleared. The Czech Claude prompt in llm_enrichment does not name enforcement as a hard stop either.
- Suggested fix: Add ("výkon zástavního práva", "distress", r"vykon\w*\s+zastavn\w*\s+prav\w*") before the lien rule and make sure the overlapping lien hit does not add a second entry (see how the Slovak screen handles 'výkon záložného práva'). Name it as HIGH in _LV_SYSTEM_CZ. Send stored Czech PASS verdicts back once: there is no lv_rules_cz version today, _rescreen_lv_passes is Slovak only.

### [medium] A private creditor's lien is cleared when a bank's name appears in the same creditor phrase (an assignee, a co-creditor, a legal successor)

- Where: `modules/lv_screen.py:365`
- Reproduced: yes; not double-checked
- When: 'Záložné právo v prospech Kováč Peter ako postupník Slovenskej sporiteľne' or '… v prospech Kováč Peter a Tatra banka a.s.' Bank claims sold to private persons or collectors are common on distressed flats.
- Effect: A private or debt-collector lien is shown as '1 bank lien(s)' and the title as clean.
- Cause: is_bank searches for a bank name anywhere in the creditor text of up to 60 characters. _NAME_END does not stop at 'ako postupník', 'postupca', 'právny nástupca' or ' a ', so 'Kováč Peter ako postupník Slovenskej sporiteľne' contains 'sporiteln' and counts as a bank. The Czech screen shares the logic.
- Suggested fix: In both _NAME_END patterns cut at postupnik|postupca/postupitel|pravn\w* nastupc|nastupnic|ako|jako. When the span joins two holders with ' a ' or '/', require every part to be a bank, taking care of 'Česká a slovenská…' and 'UniCredit Bank Czech Republic and Slovakia'. A lien that does not pass this test should block.

### [medium] The standard 'Závazek nezajistit zást. pr. …' / 'Závazek neumožnit zápis nového zást. práva …' entries that go with a Czech mortgage reject the flat as if a private lien were on it

- Where: `modules/lv_screen_cz.py:100`
- Reproduced: yes; not double-checked
- When: An ordinary bank mortgage registered since 2014 with the bank's negative pledge next to the lien, both citing the same mortgage deed. Banks register these routinely.
- Effect: A normal mortgaged Czech flat with its výpis pasted is REJECTED ('zástavní právo in favour of podle obč.z. ze dne 01.02.2020 (NOT a bank)') and drops out of the deal lists. Only the optional Claude read can bring it back.
- Cause: No rule names these entry types (they abbreviate 'zást. práva'). The only 'zástavního práva' in the entry is in its 'Listina Smlouva o zřízení zástavního práva podle obč.z. …'. In screen_lv the back-reference test then finds the previous lien behind a '•', so it is treated as a new lien with no readable creditor ('podle obč.z. ze dne …') and blocks. With a shorter Listina the same entry gives UNVERIFIED instead.
- Suggested fix: Add a lien-kind rule for these types, e.g. r'zavazek\s+(?:nezajistit|neumoznit)[^\n•]*', cleared by its own 'Oprávnění pro' bank like 'zákaz zcizení'. Then the Listina phrase is a back-reference within its own entry. Held by a non-bank it should still block.

### [medium] RE-VERIFY LV with the cadastre unreachable turns a REJECTED flat (even an exekúcia) into UNVERIFIED and puts it back in the deal lists

- Where: `modules/debt_bot.py:522`
- Reproduced: yes; not double-checked
- When: The owner presses RE-VERIFY LV on a rejection while the cadastre is down or slow. The button allows only 2 tries of 15 s, the portal geo-blocks foreign IPs, and DNS was down on four December days.
- Effect: A flat rejected for enforcement rejoins scoring, alerts and lists as merely UNVERIFIED, and the card no longer shows the reason. Nothing restores the rejection until a later read succeeds (7 days later at the earliest).
- Cause: _check_and_store stores whatever the check returned. A lookup that failed (enrich_lv status ERROR) gives UNVERIFIED, which overwrites REJECTED together with its detail and soft flags. Nothing new was read, yet a proven encumbrance is removed. tests/test_audit3_sk_lv.py documents this for a PASS (a failed re-check must not keep the tick), which is the safe direction. No test or README line covers REJECTED, where it is the unsafe one; the only trace is the REJECTED tab's message 'No longer rejected, but unverified'.
- Suggested fix: Mark lookup failures in check_flat_lv (e.g. extra lookup_failed=True when enrich_lv's status is ERROR). In _check_and_store, when the stored status is REJECTED, the LV number and k.ú. are unchanged and the lookup failed, keep the rejection and return a 'couldn't be re-checked: …' message for the tab. Keep the PASS behaviour as tested.

### [medium] A cadastre maintenance or error page served with HTTP 200 is cached as a good deed for 30 days, so the daily run keeps re-reading the error page

- Where: `kataster_scraper.py:654`
- Reproduced: yes; not double-checked
- When: The portal, or the zbgis proxy used after a 403, answers 200 with a maintenance or blocked page while the LV step runs. The code's own comment expects this.
- Effect: The flat stays UNVERIFIED for up to 30 days although the portal recovered. In the reproduction the real deed carried an exekúcia, which the weekly re-check never saw. Only a manual RE-VERIFY gets past it.
- Cause: fetch_lv_text accepts any answer of 50+ characters, and enrich_lv sets status OK and calls _cache_put (line 660) without checking that the text is an LV. check_flat_lv recognises the page ('no part C … an error or maintenance page?') but the cache entry stays valid for CACHE_TTL_DAYS. enrich_parcel does the same for plot LVs. It also overwrites a good cached deed.
- Suggested fix: Cache an LV text only when it has a part C heading (the same test as debt_bot._has_part_c), or treat a text without one as CadastreError in fetch_lv_text. Alternatively, in _cache_get ignore OK entries whose lv_text has no part C.

### [medium] 'Erase owners' data' leaves a Slovak flat's deed text, owner names and Claude's summary in the database

- Where: `database/title_deeds.py:334`
- Reproduced: yes; not double-checked
- When: The admin ticks 'I want to erase it' on a Slovak flat's card after an owner's GDPR request.
- Effect: The screen promises to delete 'the stored deed text, the cadastre's answer, Claude's reading of it', then reports '0 record(s)' while everything stays (cadastre_cache for up to 180 days, the summary for good). The owner would then confirm an erasure that did not happen.
- Cause: erase_owner_data clears lv_documents, lv_checks and contract_drafts. A Slovak deed is not in any of them: its text and owners are in cadastre_cache (key lv|area|number, plus the plot's row with owner names and addresses), and no code writes lv_checks any more. Claude's reading is in listings.lv_summary, and creditor names are in listings.lv_detail and rejections_log.detail; none of these is touched. The test inserts lv_checks rows by hand, so it does not notice.
- Suggested fix: Also delete the listing's cadastre_cache rows: lv|<cadastral_unit_code or cadastral_area normalised>|<lv_number> for both area spellings, and the plot row <area>|<cadastral_number>|C. Set listings.lv_summary to NULL. In lv_detail, lv_soft_flags and rejections_log.detail keep the kind of entry but drop the names (e.g. cut after 'in favour of'). Test it through reverify, not with hand-made lv_checks rows.

### [medium] A Czech PASS is never checked again when the card has no LV number

- Where: `database/title_deeds.py:117`
- Reproduced: yes; not double-checked
- When: Paste a výpis on a Czech card, leave 'Flat's own LV no.' blank, press RE-VERIFY LV: PASS. Then track the deal for weeks.
- Effect: The verdict stays CLEAN for the listing's whole life. Alerts, filters and the snag list that ask for a clean LV keep accepting a deed that may be months old. The card adds a small 'old result' note, but the status never changes.
- Cause: get_pending_lv re-reads a PASS only when COALESCE(lv_number,'') != ''. A Czech flat is verified by its pasted výpis, not by the LV number, and lv_cz.check_text passes it with the number field empty (it reads the number from the výpis but does not store it). So neither the 30-day re-check nor the weekly one for deals in OFFER or later selects it, and CZ_LV_MAX_VYPIS_AGE_DAYS is never applied again.
- Suggested fix: In both PASS clauses use (COALESCE(lv_number,'') != '' OR market = 'cz'), or OR id IN (SELECT listing_id FROM lv_documents). Optionally store the LV number stated on the výpis when the card's is blank.

### [medium] A Czech výpis pasted without its date line passes at any age, and each re-check stamps the old text as checked today

- Where: `modules/lv_cz.py:137`
- Reproduced: yes; not double-checked
- When: The owner copies the výpis from the part headings down, or reads a photo whose header is cut off, so the date line is missing.
- Effect: A 200-day-old deed is shown as 'LV CLEAN · checked today', and the ⚠ old-result note never appears. README promises that PASS needs a výpis no older than 30 days.
- Cause: The age limit runs only when vypis_date() finds 'stav evidovaný k datu …' ('if as_of and …'). Without that line the text passes, and neither the verdict nor the card says that its date is unknown. lv_documents.added_at, which bounds the text's age, is never looked at. The 30-day PASS re-check then screens the same stored text again, passes it and sets lv_checked_at to now.
- Suggested fix: Pass the document's added_at into check_text. When no date is stated, use added_at as the latest possible date: over MAX_VYPIS_AGE_DAYS gives UNVERIFIED, and younger says 'the výpis states no date — check it'. Existing tests treat an undated fresh text as PASS, which can stay.

### [medium] Slovak check: the building plot's LV number entered as the flat's gives LV CLEAN although that deed lists no flat

- Where: `modules/debt_bot.py:119`
- Reproduced: yes; not double-checked
- When: The card and LV TO-DO show 'plot LV 900' beside an empty 'Flat LV no.' box. The owner types 900, or an agent sends the land's LV, which is a common mix-up.
- Effect: A clean land deed marks the flat itself as verified clean, so liens and executions on the flat's real LV stay unseen.
- Cause: check_flat_lv screens whatever LV it is given. It never compares lv_number with the stored plot_lv_number and never checks that part A lists a flat ('Byt'/'byt č.'). The Czech check gained exactly this guard in audit 2 ('This is the building's and land's LV'); the Slovak one did not.
- Suggested fix: On a would-be PASS, return UNVERIFIED when part A (text before 'ČASŤ B') names no flat, i.e. no (?<!\w)byt(y|u|ov)? or 'číslo bytu'. When lv_number equals plot_lv_number and no flat is listed, say so in the message. A building LV that lists its flats must stay allowed, since the README says some buildings share one LV. Existing tests with texts without part A need the check limited to texts that have a part A heading.

### [medium] The daily run overwrites a title-deed verdict the owner obtained while the Claude batch was running

- Where: `modules/debt_bot.py:470`
- Reproduced: yes; not double-checked
- When: During the LV step the owner types a flat's LV number and presses RE-VERIFY LV, or pastes a výpis. The window is the cadastre reads plus the batch wait, so it is much longer than before the batch change.
- Effect: A fresh REJECTED (exekúcia) is replaced by the stale 'UNVERIFIED — no map pin' or an old PASS, and the flat returns to the deal lists with the LV number still filled in. The reverse, a fresh PASS lost, happens too.
- Cause: Since 7758167/5f528e5 (EF3) run_debt_filter(batch=True) checks all listings first, waits for the Message Batch (up to 20 minutes plus one-by-one retries), then stores every result from the rows read at the start. It never re-reads the row. RE-VERIFY LV on a card is not blocked by a running pipeline.
- Suggested fix: Add lv_checked_at to _LV_ROW_COLUMNS. Before storing a batched result, read the row again (get_lv_row) and skip it when lv_checked_at, lv_number, cadastral_area or lv_status changed since it was picked. For Czech rows also compare lv_documents.added_at. Results that need no Claude read could be stored straight away.

### [medium] Seller check: a company register that could not be reached is shown with a green tick

- Where: `dashboard/due_diligence.py:148`
- Reproduced: yes; not double-checked
- When: CHECK THE COMPANIES while ARES or registeruz.sk is down, answers 5xx, or DNS is out, as on four December days.
- Effect: The due-diligence card shows '✅ 36123456 — Register účtovných závierok: register not reachable' in green for a seller that may be dissolved or insolvent.
- Cause: check_company reports an unreachable register only in 'status' and leaves 'warnings' empty. The page decides red or green by 'warnings' alone, so a failed lookup goes to st.success.
- Suggested fix: Return an explicit 'ok': False from check_company in the except branch, and show st.warning('⚠ … not checked') for it. Use st.success only when the status starts with 'checked'.

### [low] 'Nejde o družstevný byt' / 'nie v družstevnom' is read as a cooperative flat, and then the flat's LV number is never checked

- Where: `modules/debt_bot.py:234`
- Reproduced: yes; not double-checked
- When: An ad that stresses personal ownership: 'Byt je v osobnom vlastníctve, nie v družstevnom.'
- Effect: The card states that the cooperative owns the flat and banks rarely lend on it, which is false. The title can never be verified, however often RE-VERIFY LV is pressed.
- Cause: _COOP_SK_RE excludes only words directly before 'družstevný' ('nie je ', 'nie ', 'bývalý '…). 'nejde o', 'nie v', 'nie je to', 'v bývalom' and 'postavený ako' are not covered. check_listing returns the cooperative note before it looks at lv_number, so an entered number is ignored and there is no way to override it. _COOP_RE in modules/lv_cz.py:47 has the same gap ('nejedná se o', 'nikoliv v', 'není to', 'v bývalém').
- Suggested fix: Test each match separately: ignore one whose preceding ~20 characters hold (nie|nejde|nejedna|neni|nikoliv|povodne|byval\w*|postaven\w*) with at most two short words in between. If the text also says 'osobné/osobní vlastníctvo' or 'OV' and all family matches are negated, it is not cooperative. For Slovakia, when an own LV number is set, read that LV and add the note instead of refusing.

### [low] A Slovak seller company's IČO printed with spaces is cut in two, so the company check is not offered and a false owner appears

- Where: `modules/seller_check.py:88`
- Reproduced: yes; not double-checked
- When: A deed owned by a company whose IČO is printed in the usual spaced form. _ICO_RE is written to accept that form.
- Effect: The due-diligence card lists 'STAV PLUS' without an IČO, shows no CHECK THE COMPANIES button, and lists 'Spoluvlastnícky podiel: 1/1' as a person who sells the flat.
- Cause: owners() splits part B at any 1–3 digit number followed by a capital letter. In 'IČO: 36 123 456 Spoluvlastnícky podiel' the last group '456' matches as an entry number, so the IČO regex sees only '36 123'. The remaining 'Spoluvlastnícky podiel: 1/1' becomes an owner. House numbers without a comma ('Hlavná 12 Nitra') split in the same way.
- Suggested fix: Join spaced IČO digits before splitting (re.sub(r'(I[ČC]O\s*:?\s*\d{2})\s?(\d{3})\s?(\d{3})', r'\1\2\3', body)), accept an ordinal only when it is the next expected number, and skip names starting with 'Spoluvlastnícky' or 'Por. číslo'.

### [low] Failing baseline test: auctions_sk.refresh(today=…) still selects auctions by the real date

- Where: `database/auctions.py:83`
- Reproduced: yes; not double-checked
- When: Running the test suite after 18 Dec 2026, or calling refresh with any other day. Production calls refresh() without `today` and is not affected.
- Effect: A permanently red test in CI, which hides real failures. No wrong result for the owner.
- Cause: refresh() takes `today`, but auctions_without_detail() filters with date.today(). The test's auction is on 18 Dec 2026 and the machine's date is 22 Dec 2026, so its record is no longer 'upcoming' and is not read. The scraping logic is right; the parameter is only half wired. The test began failing on 19 Dec purely because time passed.
- Suggested fix: Give auctions_without_detail(limit, today=None) the date and pass refresh's `today` at modules/auctions_sk.py:150. The test then passes unchanged.

### [low] P5: the Slovak title-deed step looks up nothing because no listing has a portal map pin, and its log line hides that

- Where: `modules/debt_bot.py:504`
- Reproduced: yes; not double-checked
- When: Every daily run whose pending Slovak listings have neither a portal pin nor an LV number.
- Effect: The owner believes the building lookup runs and finds nothing, while it has never been attempted. Each such flat needs its LV number typed in by hand.
- Cause: check_plot uses only coords_source='listing', a pin the portal itself shipped. Points geocoded by Location IQ are stored as 'geocode' and are never used, which is deliberate (README and test_geocoded_coordinates_are_not_used_to_pick_a_parcel). So moving the step after Location IQ would change nothing. In 5 weeks of runs no pending Slovak listing carried a pin: a single lookup would take seconds, yet 53 listings finish within one second. The follow-up works: upsert_listing sends an UNVERIFIED listing back to PENDING when a pin arrives, and get_pending_lv retries pinned or numbered ones after 7 days. The message '0 building plot(s) found from map pins' reads as if pins were tried without a result.
- Suggested fix: Count listings without a pin, pins that missed a building and failed lookups separately, and say e.g. '53 without a map pin from the portal, so no building looked up', also in the step's stored message. Separately, check on a live Nehnuteľnosti/Topreality page whether the coordinates sit in embedded JSON that scraper/geo.py does not read: the detail-page parsers look only at JSON-LD and og/place meta tags.

## database

### [high] ERASE leaves a Slovak flat's deed text, owner names and Claude's reading in place

- Where: `database/title_deeds.py:334`
- Reproduced: yes; not double-checked
- When: An owner asks for erasure of a Slovak flat whose LV number was entered and checked. The admin ticks the box and presses ERASE on its card. This is the normal case for every Slovak flat.
- Effect: The card says 'Erased: 0 record(s)' in green while the deed with names, birth dates and executions still shows under 'Read part C' and in the memo. The screen and README say the deed text, the cadastre's answer and Claude's reading are deleted. A GDPR erasure is confirmed that did not happen.
- Cause: erase_owner_data() clears lv_documents (pasted Czech deeds), lv_checks and contract_drafts. Nothing in the app ever writes lv_checks (no INSERT outside tests). A Slovak deed and the cadastre's raw answer are in cadastre_cache, and Claude's reading is in listings.lv_summary and lv_detail, with copies in lv_soft_flags and rejections_log.detail. None of those is touched. The existing test passes because it inserts lv_checks rows by hand.
- Suggested fix: Also delete the listing's cadastre_cache rows (the LV key built from cadastral_unit_code and cadastral_area with lv_number, and any parcel row for its parcel). Set lv_summary, lv_soft_flags and rejections_log.detail to NULL, and replace lv_detail with the plain verdict reason. Decide whether the next recheck may fetch the deed again, since lv_number stays. Test it through kataster_scraper._cache_put and set_lv_analysis, not lv_checks.

### [high] A good backup cannot be restored over a damaged live database

- Where: `modules/backup.py:452`
- Reproduced: yes; not double-checked
- When: The live sovereign.db is damaged (disk fault, truncated volume, power cut) and the owner runs the documented restore command. That is the case backups exist for.
- Effect: The restore ends in a traceback and nothing is restored, although the backup is sound. README gives no way round it, and in Docker the file sits on a named volume the owner cannot easily reach.
- Cause: restore_database() first calls save_live_copy(), which opens and copies the live file, and then writes through database.get_conn(). With a damaged header or a truncated file, 'PRAGMA journal_mode=WAL' raises sqlite3.DatabaseError and nothing catches it. With the save step stubbed out, get_conn() for the destination still fails the same way (r2b.py), so both steps need handling.
- Suggested fix: Catch sqlite3.DatabaseError (but not OperationalError such as 'locked') around the save and the open of the destination. On that error move the damaged file with its -wal and -shm to backups/pre-restore-<time>.damaged.db, say so, and restore into a new file at the same path.

### [medium] The 'A COPY FAILED LV' warning disappears when the rejected copy's ad is taken down

- Where: `database/listings.py:208`
- Reproduced: yes; not double-checked
- When: The same flat is on Nehnutelnosti and Topreality. The Nehnutelnosti copy is LV-REJECTED for an exekúcia, and its ad is then withdrawn or goes unseen for 21 days while the Topreality ad stays up. The next daily run ends with this step.
- Effect: The remaining copy goes back to the deal lists as an ordinary unverified flat with no sign that its title deed already failed. The owner can make an offer on a flat the app knew carries an execution.
- Cause: mark_duplicates() clears dup_lv_failed on every row on each run and works it out again only from rows with is_active = 1. Once the LV-rejected copy is retired, the copies still listed elsewhere lose the flag. The docstring says the failed deed 'is that flat's, whichever portal carried it'; only the grouping is documented as ending when a copy goes inactive.
- Suggested fix: Let inactive REJECTED rows take part in the matching for dup_lv_failed only, never in dup_group. Or keep dup_lv_failed once set until the listing's own LV is read as PASS.

### [medium] Restoring a backup from before accounts removes the login

- Where: `modules/backup.py:452`
- Reproduced: yes; not double-checked
- When: The owner shares the dashboard over Tailscale with accounts, SIGNUP_PASSWORD has been removed as instructed and DASHBOARD_PASSWORD is empty. They restore any copy from before 4 Dec 2026, such as the 30 Nov monthly copy, which is kept until about May 2027. A later copy likewise brings back deleted accounts and old passwords.
- Effect: Everyone who can reach the address gets in with no login and with admin rights: paid buttons, notes, deeds, portfolio. Nobody is told.
- Cause: A restore replaces every table, including accounts. dashboard/login.mode() returns 'accounts' only while SIGNUP_PASSWORD is set or an account exists, else 'password' or 'open'. README tells the owner to remove SIGNUP_PASSWORD once everyone has an account, and says DASHBOARD_PASSWORD is no longer used. The restore says nothing about logins.
- Suggested fix: Read the live accounts table before the restore and write it back afterwards when it held accounts, so logins never change with a restore. At the least, print a clear warning when the restored database has no accounts and the live one had some.

### [medium] A listing whose district changes keeps the rent and surplus of the old district

- Where: `database/listings.py:704`
- Reproduced: yes; not double-checked
- When: A listing is first saved as 'Košice' (the search card or URL slug names only the city) and a later scrape of its page gives 'Košice I' or 'Košice - Sever'. Topoľčany to Šaľa behaves the same. Of 22 pairs tried, 5 stayed stale; every Bratislava pair was caught.
- Effect: The card keeps a wrong rent for good: 630 EUR instead of 810 EUR a month, and a surplus of -229 EUR instead of -67 EUR. Grade, cash-flow filter and alerts use it.
- Cause: upsert_listing() overwrites district with any non-blank value, but drops the cash-flow score only when the district was blank before. The requeue checks in run_scoring() compare the class, max offers and property tax, not rent_key. When the two districts share a median and a tax rate, nothing notices that the rent key changed.
- Suggested fix: In upsert_listing() drop the score whenever the incoming district is non-blank and match_rent_key() gives another key than for the stored one. To repair rows already stale, also requeue scores whose stored rent_key no longer matches the listing's district.

### [medium] A starred or staged flat drops out of TODAY and the lists when a cheaper portal copy appears

- Where: `engine/duplicates.py:275`
- Reproduced: yes; not double-checked
- When: You star a Nehnutelnosti flat, move it to OFFER and type its LV number (not yet verified). Another portal then lists the same flat 1,000 EUR cheaper, and the daily merge makes that copy the primary.
- Effect: TODAY no longer lists the flat under Starred or 'Title deed to check' and shows it as a new deal instead. The card has no stage and no LV number. Its price cuts leave 'Price cuts on flats you follow'. DEAL PIPELINE still has it.
- Cause: one_per_flat() and group_duplicates() pick the shown copy by LV PASS, then price, then first seen. Star, deal stage, note, typed LV number and viewing belong to one listing id, and neither the choice nor the shown row looks at the other copies' ones. 'Hide portal copies' is on by default, so the followed copy is hidden and the shown one has none of it.
- Suggested fix: In dashboard/view.py mark rows that are starred or in an open stage, and let one_per_flat() prefer such a copy right after LV PASS. Or carry the star and stage of any member onto the shown row.

### [low] Telegram reports a flat as new, or as gone, only because its portal copies changed

- Where: `modules/alerts.py:138`
- Reproduced: yes; not double-checked
- When: A flat you were already told about gets a second portal copy. Or the followed copy's ad is withdrawn while the other portal still lists the flat.
- Effect: The same flat is announced again as a new deal. A followed flat still for sale is reported under 'Gone from the portals: sold or withdrawn?', so the owner may drop a live deal.
- Cause: _deal_key() is the listing id for a single listing and 'group:<primary id>' once it has a copy, so the key changes when a copy appears or the primary switches, and the flat no longer counts as told. Separately, gone_followed() judges the followed id alone and does not look for the same flat still active under another portal's row.
- Suggested fix: Count a flat as told when any member's id or 'group:<member id>' was sent, and mark every member as sent. For gone flats, match the retired row against active rows with engine.duplicates.is_same_flat and leave it out, or say which portal still lists it.

### [low] init_db puts out-of-country coordinates back on a listing after upsert_location refused them

- Where: `database/schema.py:648`
- Reproduced: yes; not double-checked
- When: A foreign flat on a Czech portal (Nesebar, Limassol, Pattaya in the live log), or a namesake village, that a geocoder places abroad; _geocode_google returns its first result with no country check. The next pipeline start or dashboard restart runs init_db().
- Effect: The listing gets coordinates in another country, which the satellite and map links use. The rule from audit item 15 is undone at every start.
- Cause: upsert_location() stores the geocode in location_scores but does not copy a point outside the market's country to the listing. _backfill_listing_coords(), run by every init_db(), copies location_scores.lat/lng onto any listing with a NULL lat and makes no as_pin check.
- Suggested fix: Run the backfill in Python through scraper.geo.as_pin with each listing's market, and clear stored 'geocode' coordinates that fail the check.

### [low] Every backup leaves -shm and -wal files, and a failed one leaves a full readable database copy (P11)

- Where: `modules/backup.py:242`
- Reproduced: yes; not double-checked
- When: Every daily run. Also 'check' on a plain .db or a pre-restore copy, and on any .gz (.unpacked-*). The full copies come from a full disk, an unavailable backups folder or a kill during the backup step.
- Effect: Two stray files a day in data/, and strays in backups/ that prune() never removes. After a disk-full failure, each failing day adds an uncompressed copy of the whole database, which makes the full disk worse. That copy holds owners' names, is mode 0644 and is never pruned.
- Cause: The copy inherits WAL mode from the live file. integrity_problem() opens it with mode=ro, which creates -shm and -wal files that a read-only connection cannot delete on close; backup_database() and _plain() then remove only the main file. If the gzip step fails, neither data/.backup-<day>.tmp nor <name>.part is removed, and later runs clean up only a file of their own day. The .tmp never gets _private().
- Suggested fix: After src.backup(dst), run PRAGMA journal_mode=DELETE on dst in backup_database() and save_live_copy(), and open read-only checks with immutable=1. Put the whole build in try/finally that removes tmp, its -wal and -shm, and .part; chmod tmp at once. At the start of a run, sweep old .backup-*, .unpacked-*, *.part and pre-restore-*-shm/-wal files.

### [low] 'Since your last visit' is shared by all accounts, so one person's visit hides new deals from another

- Where: `dashboard/tabs/today.py:42`
- Reproduced: yes; not double-checked
- When: Two accounts. Anna opens the dashboard on 18 Dec, Bea on 21 Dec at 08:00, and Anna again at 09:00.
- Effect: Anna's TODAY counts from Bea's visit an hour earlier. Deals and price cuts of the last three days are missing from 'New deals ... since your last visit', and nothing says so.
- Cause: since_last_visit() reads and writes app_state 'last_visit' without personal.key(). The accounts change made filters, saved searches and prefs per person but missed this key; it is also not in personal._PERSONAL_KEYS for adoption by the first admin.
- Suggested fix: Use personal.key('last_visit') for the read and the write, and have adopt_unowned() copy 'last_visit' to the first admin.

### [low] The privacy notice and ERASE say backups reach about 6 months, but pre-restore copies can stay for years

- Where: `modules/backup.py:173`
- Reproduced: yes; not double-checked
- When: Any restore. The full copy of the live database saved by it stays until 14 more restores have been made.
- Effect: The owner tells someone who asked for erasure that their data is gone from backups within about six months, while an uncompressed full copy with the deed text stays in backups/ indefinitely.
- Cause: prune() keeps the newest BACKUP_KEEP (14) pre-restore-*.db files by count, with no age limit. retention_text() describes only the dated copies and says 'the oldest is up to about 6 months old'.
- Suggested fix: Have prune() also delete pre-restore copies older than the stated reach (BACKUP_KEEP_MONTHLY months), or name them in retention_text().

### [low] The off-site copy of the day's data export is not refreshed when the new file has the same size

- Where: `modules/backup.py:324`
- Reproduced: yes; not double-checked
- When: Between two runs on the same day a vibe score goes from 8 to 2, or a price or note changes to one of the same length.
- Effect: The off-site JSON for that day keeps the old values for good, and the run reports '0 file(s) copied'. The .db.gz copies are not affected, because each day's first copy never changes.
- Cause: copy_off_site() treats a file as already copied when the sizes match. your-data-<day>.json is rewritten by every run of the day (Slovak, then Czech, then retries), and a changed score, digit or word of equal length leaves the size unchanged.
- Suggested fix: Also copy when the source's mtime is newer than the target's (copy2 keeps mtimes), or always copy the newest day's JSON.

### [low] Two processes upgrading the same database at once: one crashes with 'duplicate column name'

- Where: `database/personal.py:108`
- Reproduced: yes; not double-checked
- When: An update that adds a column, then 'docker compose up -d --build': the scheduler's catch-up run calls init_db() while a dashboard tab left open reconnects and calls it too. The window is short in real use; the test starts both processes at the same moment.
- Effect: The dashboard shows an error page until it is reloaded, or the scheduled run is recorded as failed and waits an hour for its retry. No data is lost.
- Cause: ensure_by_user() and the _ensure_*_columns() helpers in schema.py read PRAGMA table_info and then ALTER TABLE without holding a write lock. The second process still sees the column missing and its ALTER fails. Only _rebuild_rent_comps_with_market() uses BEGIN IMMEDIATE and checks again.
- Suggested fix: Add one helper add_column(conn, table, name, type) that ignores 'duplicate column name', and use it in every _ensure function. Or run the migrations in init_db() inside BEGIN IMMEDIATE.

## scrapers_sk

### [high] Bazoš sale cards replace the portal's own town with another place named in the ad (Šamorín becomes Bratislava, Handlová becomes Martin), giving false GREENs

- Where: `scraper/bazos.py:129`
- Reproduced: yes; not double-checked
- When: Any Bazoš flat in a town outside the ~75-name list whose text says 'Bratislava 25 min', 'dobré spojenie Trenčín' or 'Martin 0905…'; or any Bratislava ad naming its city part in the title. Both are everyday wording.
- Effect: The flat is stored, rented and benchmarked in the wrong town. An above-market Šamorín flat grades GREEN against Bratislava's 3 914 €/m² instead of 2 015, and ordinary Vrakuňa and Rača flats grade YELLOW instead of WHITE.
- Cause: `matched = _extract_location_from_text(addr) or _extract_location_from_text(card_text)`: when the matcher does not know the town in div.inzeratylok (its list lacks Prievidza, Handlová, Sereď, Šamorín, Dubnica, Myjava and others), it scans title, description and seller name, and any known place there wins over the portal's own location. `_HUB_CITIES` also lets a bare 'Bratislava' through when no other known town is named. In the other direction, addr 'Bratislava 821 07' matches at once, so a city part in the title ('Vrakuňa', 'v Rači') is never read and the flat is judged against the city-wide median. The rental scraper was fixed for both (test_a_rental_keeps_the_portals_own_location); the sale scraper was not.
- Suggested fix: When inzeratylok has text, it decides the town: strip the postcode and store it as is if the matcher does not know it (the engine resolves municipalities to their okres). Let the title or card text only refine it to a city part of that same city. Scan the card text for a town only when the location field is empty. Reuse the rentals.py logic.

### [high] Topreality and Nehnutelnosti pages of a town missing from the matcher's list are filed under Bratislava because the site menu names it

- Where: `scraper/nehnutelnosti.py:1099`
- Reproduced: yes; not double-checked
- When: A Topreality page titled '2 izbový byt, Prievidza' with no JSON-LD address and a menu or footer naming Bratislava. The page markup in the script is constructed; the live page was not available.
- Effect: A flat at 2 172 €/m² in Prievidza (kraj median 1 878, so above market) is stored as Bratislava (median 3 914) and shown GREEN.
- Cause: `_extract_location_from_text` falls back to a regional hub when no other KNOWN name is found. Prievidza, Handlová, Sereď, Šamorín, Dubnica nad Váhom, Myjava, Banská Štiavnica, Vrútky and others are not in the list, so 'Byty Bratislava' in the menu becomes the only hit. The comment above _HUB_CITIES names exactly this menu risk but only protects known towns. Topreality calls it on the whole body text when the JSON-LD has no address, which its own comment says is common; nehnutelnosti does the same on rendered text.
- Suggested fix: Try the listing's own title first and the body only after it. Match against the municipality index the engine already has (engine/sk_municipalities.json), or at least add the missing okres towns. When the only hit is a bare hub from page-wide text, leave the district blank for address enrichment.

### [high] A garden, terrace, garage or plot size stated before the flat's is stored as the flat's floor area

- Where: `scraper/textparse.py:314`
- Reproduced: yes; not double-checked
- When: 'Byt s predzáhradkou 120 m2, úžitková plocha bytu 64 m2', 'terasa 35 m2, výmera bytu 78 m2', 'pozemok 1 250 m2, byt 58 m2': normal ad texts. A Bazoš card has no other source for the size.
- Effect: A 64 m² Bratislava flat at 250 000 € (3 906 €/m²) is stored as 120 m² (2 083 €/m²) and shown GREEN. In the other direction a good flat becomes 35 m² and WHITE. With '1 250 m2' the price is silently zeroed by the regional floor and the flat is never scored.
- Cause: area_from_text returns the first 'N m2' in 15–500 m². The accessory check `_not_flat_area_before` runs only for the bare 'N m' form, never for 'N m2', and it does not look at whether another area follows. `_AREA_M2_RE` (\d{1,4}) also reads '1 250 m2' as '250 m2' because the thousands group is not matched. topreality._size_from_text and the label/fallback scan in nehnutelnosti._scrape_detail_page split '1 250 m²' the same way, and nehnutelnosti's bare 'plocha' label takes 'Plocha terasy 24 m²'.
- Suggested fix: Collect all m² matches with grouped thousands ('1 250 m2' = 1250). Prefer one after úžitková/podlahová plocha, výmera bytu or byt/izbový. Skip a match directly preceded by záhrad/predzáhrad/teras/balk/logg/pivnic/garáž/pozem in any case ending when another plausible area exists. Keep 'byt so záhradou 72 m' as now when it is the only figure. Share the helper across the three scrapers.

### [high] Topreality still stores the dearest price on the page, so a recommended flat's price replaces the listing's own

- Where: `scraper/topreality.py:93`
- Reproduced: yes; not double-checked
- When: A Topreality detail page without a JSON-LD price that shows 'Podobné ponuky' with a dearer flat, or whose price is 'Cena dohodou'. Constructed markup; the live markup could not be checked.
- Effect: A flat asking 139 000 € is stored at 229 000 €, so a real deal is graded WHITE; 'Cena dohodou' gets an invented asking price.
- Cause: _price_from_text collects every € figure in the whole body and pick_sale_price takes the largest that is under 4× the regional median. Any other flat shown on the page (similar offers, the agency's portfolio) that costs more wins. There is no own-price element and no 'several distinct prices means none' rule, both of which nehnutelnosti got. A price-on-request flat is given a neighbour's price in the same way. repair_prices.py covers nehnutelnosti only.
- Suggested fix: Read the price next to the page's own 'Cena' label (or its price element) first; a label saying dohodou / na vyžiadanie / v RK gives 0. Without a label, return 0 when three or more distinct plausible prices are on the page, as nehnutelnosti._fallback_price does. Extend repair_prices to topreality over HTTP.

### [high] One 'page is navigating' error on a search page ends the whole Nehnutelnosti run

- Where: `scraper/nehnutelnosti.py:1299`
- Reproduced: yes; not double-checked
- When: P8: a search page still navigating (WAF redirect or client-side route change) when content() is called. It happened twice in the live log.
- Effect: The remaining search pages are not read and all cleanup passes are skipped. The scheduler counts the portal as failed, so 'Fill missing details' and the stale check for it are skipped as well, although earlier pages were saved.
- Cause: _scrape_page_playwright calls page.content() bare after a goto that waits for 'networkidle' (which timed out 18 times in the log), although _safe_content(), written for exactly this race, is used on detail pages. run() has no per-page guard, so the exception leaves the loop. The eval_on_selector_all for links just below is unguarded too.
- Suggested fix: Use _safe_content(page) and guard the link query. In run(), catch an exception per page, log it and go on, failing only when no page yielded anything. Use wait_until='domcontentloaded' plus a wait for a /detail/ link instead of networkidle.

### [medium] Topreality stores a developer project's JSON-LD lowPrice ('od 119 000 €') as a flat's asking price

- Where: `scraper/topreality.py:204`
- Reproduced: yes; not double-checked
- When: A detail page whose offer is an AggregateOffer with lowPrice/highPrice, the usual schema.org shape for a project.
- Effect: The project's cheapest starting price is set against this flat's size: 119 000 € for 70 m² in Trnava is 1 700 €/m² against a median of 2 616, 35% below, inside the GREEN band.
- Cause: `p = offers.get("price") or offers.get("lowPrice")`. The nehnutelnosti scraper refuses lowPrice/highPrice with a comment saying why; the Topreality twin was never changed (the line dates from 6a655d5).
- Suggested fix: Accept only offers['price'], as _merge_ld does in nehnutelnosti.py.

### [medium] repair_prices.py wipes correct prices when the page could not be opened

- Where: `repair_prices.py:90`
- Reproduced: yes; not double-checked
- When: Running the repair while DNS is down (four days in December), or when a page load times out or the browser is refused. Suspects include every pair of different-sized flats at the same round price.
- Effect: Good prices and their price history are deleted and the rows go back to PENDING. The summary says 'cleared (page states no single price)' and 'failed 0', which is untrue.
- Cause: _scrape_detail_page swallows a failed goto and returns {}. _read_proposals only counts an exception as 'failed', so {} becomes price 0 / gone False, and decide() says 'cleared'. set_listing_price(id, 0) then zeroes the price and calls forget_price. enrich_pending treats {} correctly as 'no read'.
- Suggested fix: In _read_proposals, treat an empty detail (`if not detail`) as failed and skip it. Clear only when the page was really read (title, size or text present).

### [medium] A DNS outage, or a computer that sleeps, sends portals that never refused anything through paid ScraperAPI

- Where: `scraper/_http.py:159`
- Reproduced: yes; not double-checked
- When: P2: DNS down at the start of the runs of 9, 19, 20 and 21 Dec, and a computer that sleeps. The scheduler is one long-lived process, so the retry an hour later, and possibly the next day's run, inherit the route. Needs SCRAPER_API_KEY set.
- Effect: Every listing page of all HTTP portals spends a credit although a direct read would work, and once credits run out the portals fail. The log also says the portal turned the read away, which is false.
- Cause: Two faults in the new fallback (c829575). (1) Every requests.ConnectionError counts as 'the site turned the direct read away', including a failed name lookup; make_session's warm-up does the same at line 185. The host is then proxied for 6 h. (2) ROUTE_TTL_S is measured with time.monotonic(), which stops while the machine or Docker VM is suspended, so six hours can outlast the night. The comment promises 'every daily run tries the cheap way first again'.
- Suggested fix: Do not remember the host on a name-resolution or 'network unreachable' error (NameResolutionError / 'Failed to resolve' / gaierror); just raise. Remember it after a connection error only if the ScraperAPI read then succeeded. Measure the TTL with time.time(), or clear _proxied at the start of each pipeline run.

### [medium] Ads titled PREDANÉ, REZERVOVANÉ, 'Kúpim' or 'Prenajmem' are stored as flats for sale and graded GREEN

- Where: `scraper/textparse.py:263`
- Reproduced: yes; not double-checked
- When: Slovak agencies leave the ad up and prefix the title with REZERVOVANÉ or PREDANÉ; private sellers post 'Kúpim' and 'Vymením' ads in the wrong section.
- Effect: The owner gets GREEN deals and alerts for flats that are already sold or that someone wants to buy; 'Kúpim … 110 000 €' is a buyer's budget, not an asking price.
- Cause: is_excluded_listing knows no availability or wanted-ad words. Only developer API items are checked for 'predan/rezervovan' (_is_unavailable). The rental stem 'prenajom' does not match 'prenajmem(e)' or 'podnájom'. A house named without an accessory ('4-izbová drevostavba', '4-izbová radovka', 'Predám dom, 4-izbový') and a whole 'bytový dom' also pass.
- Suggested fix: Exclude titles that start with or carry PREDANÉ/PREDANÝ/REZERVOVANÉ/REZERVÁCIA as a status, or start with kúpim/hľadám/vymením (keep 'predám alebo vymením'). Add 'prenajm' and 'podnaj' as deal stems with the exception in the next finding. Apply the room-count house rule without an accessory. Deactivate rather than drop, so a stored flat that becomes reserved leaves the list.

### [medium] Flats for sale described as 'vhodný na prenájom' are thrown away, as are flats 'pri hoteli', on Hotelová or in 'Záhradné mesto'

- Where: `scraper/textparse.py:159`
- Reproduced: yes; not double-checked
- When: 'Investičný 2-izbový byt, vhodný na prenájom' is the standard headline for a buy-to-let flat.
- Effect: The flats this app exists to find are never stored, or are deactivated with their price zeroed by _deactivate_non_apartments. Only a count is logged.
- Cause: Stems in ALWAYS_EXCLUDE_KEYWORDS exclude wherever they stand, before any flat noun or street check. 'prenajom' therefore hits 'vhodný/ideálny na prenájom' and 's prenájomníkom', and 'hotel' hits a landmark or a street; the Czech filter has the Hotelová street exception, the Slovak one does not. Non-accessory stems (budov, obchodn, kaviar) exclude a flat named by room count alone, and 'zahrad' excludes 'Záhradné mesto - 2-izbový byt'.
- Suggested fix: Do not count 'prenajom' after vhodn/idealn/urcen/moznost… + na, after 's' (s prenájomníkom), or when the title says predaj/predám; keep excluding a title led by prenájom. Apply the street and 'pri/oproti/vedľa' landmark checks to 'hotel', as cz_common does. Let a room count name the flat for a keyword after v/pri/blízko.

### [medium] A 'Cena dohodou' flat on Nehnutelnosti gets a garage's or a neighbour's price when fewer than three prices are on the page

- Where: `scraper/nehnutelnosti.py:151`
- Reproduced: yes; not double-checked
- When: Price-on-request flats have price 0, so enrich_pending re-reads them on every run. It takes only one read where the promoted strip has not rendered (or shows two cards) while the text offers 'garážové státie za 18 000 €'. After that upsert_listing never clears the price.
- Effect: An invented asking price is stored for good (18 000 € or 189 000 € for a flat that states none) and then scored and compared.
- Cause: _fallback_price returns the largest of one or two distinct figures anywhere in the text. A heading that says the price is on request is ignored, as is an own-price heading with a suffix ('139 000 € s DPH'), which _PRICE_ONLY_RE rejects, so a former price in the text wins.
- Suggested fix: If a heading matches dohod|vyžiadan|info v RK, return no price and skip the text scan. Accept a trailing 's DPH / vrátane … / + provízia' in the price-only heading. In the text scan drop figures next to garáž/státie/parkovac/pôvodne.

### [medium] A Bazoš ad whose title is edited becomes a second listing, and its price cut is not seen

- Where: `scraper/bazos.py:137`
- Reproduced: yes; not double-checked
- When: A seller lowers the price and retitles the ad 'Znížená cena …'.
- Effect: The flat appears twice for up to 21 days with old and new price and is not grouped as a copy (the prices differ by more than 3%). No price drop is recorded or alerted, and the owner's notes, deal stage and LV check stay on the old row.
- Cause: The row id is md5 of the full href, including the title slug (/inzerat/181234567/<title>.php). Bazoš identifies the ad by its number, and bazos_cz.py already keys on that number; the Slovak scraper has no canonicalisation. That the live site changes the slug on an edit was not checked here.
- Suggested fix: Look an ad up by its /inzerat/<id>/ number: reuse the existing row's id (as upsert_listing does by URL) and update the URL. Collapse existing pairs, keeping the older row with its history.

### [medium] One timed-out Bazoš page ends the run as if the listings had run out, and the step is reported as a success

- Where: `scraper/bazos.py:292`
- Reproduced: yes; not double-checked
- When: A single read timeout or a 5xx on page 2–10. Runs in the log last hours on a sleeping computer with a flaky network.
- Effect: Up to 80% of the day's Bazoš ads are not read while the pipeline shows Bazoš as OK. Bazoš then counts as read for the stale check, so ads on later pages move towards being retired.
- Cause: scrape_page returns [] both for a failed request and for an empty page, and run() breaks on `not listings and p > 0`. There is no retry, and the return value does not say that pages failed.
- Suggested fix: Return None for a failed page: retry once, then continue with the next page. Stop only on a page that loaded and held no cards (count the cards, not the kept listings). Report the number of pages that failed.

### [medium] FILL MISSING DETAILS treats a 404 or block page as the listing: it stays active and can take a town and title from the error page

- Where: `scraper/nehnutelnosti.py:763`
- Reproduced: yes; not double-checked
- When: A pending listing whose URL answers 404/410 instead of the similar-listings grid, or an Imperva block page answered with 403 and a title, on any run that re-reads it. That the live site answers so was not checked.
- Effect: A dead listing never goes stale because every run renews last_seen_at. A listing with no title is named 'Stránka sa nenašla' or 'Pardon Our Interruption', and a blank district becomes the first town in the footer ('Žilina').
- Cause: _scrape_detail_page ignores the response status of page.goto. Any page with a <title> gives a non-empty detail, and enrich_pending.settle then upserts with last_seen_at = now and is_active = 1. The location scan runs on the error page's text too.
- Suggested fix: Read the goto response: 404/410 returns {'gone': True}; 403/429/5xx returns {} (not read). In settle, write only when something about the listing (price, size, address) was read, and do not renew last_seen_at otherwise.

### [low] Topreality blames a changed site when its search page just had a hiccup or its detail pages were refused

- Where: `scraper/topreality.py:304`
- Reproduced: yes; not double-checked
- When: P9: 16 Dec, one run with this message between working runs. A momentary failure of candidate 1 would produce it; the log cannot confirm that this was the cause.
- Effect: The portal is lost for that run over one failed request, and the owner is told to edit the scraper when nothing changed.
- Cause: _fetch_failure returns 'loaded but held no listings' if ANY candidate answered 200. If the real URL (candidate 1) gives 503 or no answer once, the three outdated candidates answer with a generic page and win. It is not retried. Separately, when the search page works but every detail page is refused, run() ends with 'Check DETAIL_HREF_PATTERNS' (line 533), because d_status is never recorded.
- Suggested fix: Retry candidate 1 once or twice before the old ones, and judge the failure by candidate 1's status first. Record the detail statuses and call _fetch_failure-style wording when links were found but no detail page loaded.

### [low] Room counts written as 'Dvojizbový', '3i', '3. izbový' or 'Garsoniéra' are not read, or are taken from another flat in the text

- Where: `scraper/textparse.py:276`
- Reproduced: yes; not double-checked
- When: Private Bazoš titles: 'Dvojizbový byt', '3i byt Žilina'.
- Effect: The room multipliers for rent and median are not applied (a garsónka's is 1.15). 'Dvojizbový byt … vymením aj za 4-izbový' is stored as 4 rooms, giving a wrong rent and benchmark.
- Cause: _IZB_RE needs a digit directly followed by optional space/hyphen and 'izb'. Words, 'Ni' (which _ROOM_COUNT_RE in the same file accepts), 'N. izbový' and garsoniéra (accepted by _APARTMENT_NOUN_RE) give None. bazos.py then falls back to the whole card text and takes the first count there.
- Suggested fix: Accept jedno/dvoj/troj/štvor/päť-izbový, 'N. izb', 'Ni'/'N-i' before byt, and garsoniéra/garzoniéra in rooms_from_title.

### [low] A URL slug with 'mestska-cast' or a Bratislava okres gives the district 'Košice, Mestska Cast' or 'Bratislava Ii'

- Where: `scraper/nehnutelnosti.py:289`
- Reproduced: yes; not double-checked
- When: Slugs such as '…-kosice-mestska-cast-sever' or '…-bratislava-ii-…' on a listing with no address on its page.
- Effect: A nonsense district on screen. The Košice part is lost: the rent key becomes Košice II (12.0 €/m²) instead of Košice I for Sever (13.5).
- Cause: _SLUG_CITIES lists the words 'mestska-cast' as if they were a place, and names missing from _SLUG_TO_DIACRITIC go through str.title(), which turns 'bratislava-ii' into 'Bratislava Ii'. The two-part limit then cuts off the real city part.
- Suggested fix: Drop 'mestska-cast' from the list (cut it out of the slug instead), add 'bratislava-i…v' to the diacritic map, and add Košice's parts from regional_prices.KE_PART_NAMES.

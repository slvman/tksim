/* Модель маржи для страницы «Маржа». Чистые функции без DOM.
 *
 * Формулы повторяют src/tksim/agents/rules.py и src/tksim/cargo/ladder.py один в один:
 * тест tests/test_margin_page.py гоняет их через node и сверяет с Python.
 * simulate() проигрывает один груз и одну машину одной ТК по правилам торга
 * (src/tksim/agents/forwarder.py, carrier.py) в рабочем времени симуляции, вместе с поправкой
 * на ценность города. planLeg() и routeScore() — план плеча и оценка маршрута на машино-день
 * (sim/planner.py, rules.RouteScore) для калькулятора круга.
 */
(function (root) {
  "use strict";

  /* Целые рубли, половина вверх, как Decimal(str(x)).quantize(ROUND_HALF_UP).
   * String(x) в JS и str(x) в Python дают одно и то же кратчайшее десятичное представление. */
  function rubles(value) {
    const negative = value < 0;
    const text = String(Math.abs(value));
    let whole;
    if (text.includes("e")) {
      whole = Math.floor(Math.abs(value) + 0.5);
    } else {
      const [intPart, fracPart = ""] = text.split(".");
      whole = Number(intPart) + (fracPart.length && fracPart[0] >= "5" ? 1 : 0);
    }
    return negative && whole !== 0 ? -whole : whole;
  }

  /* --- rules.py --- */

  const INSTANT_MARGIN_EXTRA = 5.0;

  function offerRate(price, marginPct) {
    return rubles(price * (1 - marginPct / 100));
  }

  function startingMarginPct({ desired, liftMax, spread, meanSpread, roll }) {
    if (spread != null && meanSpread != null && spread > meanSpread) return desired + roll * liftMax;
    return desired;
  }

  function reduceMargin(margin, points, floor) {
    return Math.max(floor, margin - points);
  }

  function directionMargin(origin, dest, home, homeMargin = 4.0) {
    if (dest === home && origin !== home) return homeMargin;
    if (origin === home) return 12.0;
    return 10.0;
  }

  function idleRelief(hours, perThreeHours = 1.0) {
    const h = hours < 0 ? 0 : hours;
    return Math.min(8.0, (h / 3.0) * perThreeHours);
  }

  function chainMargin(awayTrips, perTrip = 3.0) {
    return Math.min(9.0, awayTrips * perTrip);
  }

  /** Хвост цепочки для второго плеча: выгрузка первого, не город его погрузки.
   *  Рейс с выгрузкой дома обрывает хвост. Порожний подгон домой его не обрывает. */
  function secondLegAwayTrips(unload, home, awayBefore) {
    return unload === home ? 0 : awayBefore + 1;
  }

  function carrierMargin({ direction, idleHours, awayTrips, idleDiscount = 1.0, chainSurcharge = 3.0 }) {
    const raw = direction - idleRelief(idleHours, idleDiscount) + chainMargin(awayTrips, chainSurcharge);
    return Math.min(30.0, Math.max(0.0, raw));
  }

  function passesMargin(rate, cost, margin) {
    return rate + 1e-6 >= cost * (1 + margin / 100);
  }

  function minimumRate(cost, margin) {
    const threshold = cost * (1 + margin / 100);
    let candidate = Math.max(0, Math.ceil(threshold - 1e-6));
    if (!passesMargin(candidate, cost, margin)) candidate += 1;
    while (candidate > 0 && passesMargin(candidate - 1, cost, margin)) candidate -= 1;
    return candidate;
  }

  function combinedMarginClears(rateA, rateB, costA, costB, thresholdPct = 5.0) {
    const total = costA + costB;
    if (total <= 0) return false;
    return (rateA + rateB) * 100 > total * (100 + thresholdPct);
  }

  function legCoversCost(rate, cost) {
    return rate + 1e-6 >= cost;
  }

  function secondLegLiftsProfit(firstRate, secondRate, firstCost, secondCost, liftPct = 20.0) {
    const without = firstRate - firstCost;
    const together = without + (secondRate - secondCost);
    return together + 1e-6 >= without * (1 + liftPct / 100);
  }

  function roundPairAllowed(outboundRate, returnRate, outboundCost, returnCost, thresholdPct = 5.0, liftPct = 20.0) {
    // Исходящее плечо может быть ниже себестоимости. Обратное — нет.
    // Прибыль круга ≥ прибыль без обратного плеча × (1 + прибавка/100).
    if (!legCoversCost(returnRate, returnCost)) return false;
    if (!secondLegLiftsProfit(outboundRate, returnRate, outboundCost, returnCost, liftPct)) return false;
    return combinedMarginClears(outboundRate, returnRate, outboundCost, returnCost, thresholdPct);
  }

  function minimumSecondLegRate(firstRate, secondCost, firstCost, thresholdPct = 5.0, liftPct = 20.0) {
    const floors = [
      minimumRate(secondCost, 0),
      minimumCombinedRate(firstRate, secondCost, firstCost, thresholdPct),
    ];
    const extra = (firstRate - firstCost) * (liftPct / 100);
    if (extra > 0 && Number.isFinite(extra)) {
      const raw = secondCost + extra;
      if (Number.isFinite(raw)) floors.push(Math.max(0, Math.ceil(raw - 1e-9)));
    }
    let candidate = Math.max(...floors);
    const ok = (rate) => roundPairAllowed(firstRate, rate, firstCost, secondCost, thresholdPct, liftPct);
    if (!ok(candidate)) candidate += 1;
    while (candidate > 0 && ok(candidate - 1)) candidate -= 1;
    return candidate;
  }

  function minimumCombinedRate(partnerRate, cost, partnerCost, thresholdPct = 5.0) {
    const need = (cost + partnerCost) * (100 + thresholdPct) - partnerRate * 100;
    if (need < 0) return 0;
    let candidate = Math.floor(need / 100) + 1;
    if (!combinedMarginClears(candidate, partnerRate, cost, partnerCost, thresholdPct)) candidate += 1;
    while (candidate > 0 && combinedMarginClears(candidate - 1, partnerRate, cost, partnerCost, thresholdPct)) {
      candidate -= 1;
    }
    return candidate;
  }

  /* --- ценность города и маршрут целиком (rules.position_shift, RouteScore, minimum_day_rate) --- */

  /** Поправка плеча на ценность города: доля разницы «город выгрузки − город, где машина стоит».
   *  Плюс — рейс в город лучше, ставка может быть ниже; минус — в город хуже, ставка должна быть выше.
   *  Оценки нет хотя бы у одного города или доля не больше нуля — 0. */
  function positionShift(startValue, destValue, sharePct) {
    if (startValue == null || destValue == null || sharePct <= 0) return 0;
    return rubles(((destValue - startValue) * sharePct) / 100);
  }

  const ROUTE_DAY_STEP = 500;
  const ROUTE_EMPTY_STEP = 0.05;

  /* round() Python: половина — к чётному. */
  function roundHalfEven(value) {
    const floor = Math.floor(value);
    const frac = value - floor;
    if (frac > 0.5) return floor + 1;
    if (frac < 0.5) return floor;
    return floor % 2 === 0 ? floor : floor + 1;
  }

  /** Оценка маршрута одной машины целиком: деньги, поправка на ценность конечного города,
   *  машино-дни (календарные сутки), порожний и гружёный пробег. Как rules.RouteScore. */
  function routeScore({ moneyRub, positionRub, days, emptyKm, loadedKm }) {
    const resultRub = moneyRub + positionRub;
    const dayRub = days <= 0 ? resultRub : resultRub / days;
    const total = emptyKm + loadedKm;
    const emptyShare = total <= 0 ? 0 : emptyKm / total;
    return {
      moneyRub,
      positionRub,
      days,
      emptyKm,
      loadedKm,
      resultRub,
      dayRub,
      emptyShare,
      /* Маршрут даёт не меньше нормы на машино-день. Ровно норма проходит; норма не больше нуля выключена. */
      clears(floorRubPerDay) {
        if (floorRubPerDay <= 0) return true;
        return resultRub + 1e-6 >= floorRubPerDay * days;
      },
      /* Ключ выбора: больше на машино-день шагами dayStep ₽ (встроенные 500 — допуск схемы),
         затем меньше доля порожнего шагами по 5 пунктов. Шаг не больше нуля — результат точно. */
      rank(dayStep = ROUTE_DAY_STEP) {
        const empty = roundHalfEven(emptyShare / ROUTE_EMPTY_STEP);
        if (dayStep <= 0) return [-dayRub, empty];
        return [-Math.floor(dayRub / dayStep), empty];
      },
    };
  }

  /** Наименьшая ставка плеча (уже с поправкой этого плеча), при которой маршрут даёт норму на машино-день.
   *  otherResult — результат остального маршрута: ставка другого плеча с поправкой минус его себестоимость. */
  function minimumDayRate(cost, otherResult, days, floorRubPerDay) {
    if (floorRubPerDay <= 0) return 0;
    return Math.max(0, Math.ceil(cost + floorRubPerDay * days - otherResult - 1e-9));
  }

  /** Норма круга для свободной машины: снижается линейно с рабочими часами простоя и за waitHours
   *  доходит до нуля (carrier._day_min). Ноль часов — норма от простоя не зависит. */
  function dayNorm(norm, waitHours, idleHours) {
    if (norm <= 0 || waitHours <= 0) return norm;
    return norm * Math.max(0, 1 - Math.max(0, idleHours) / waitHours);
  }

  /* --- ladder.py --- */

  function makeLadder(averageRub, stepPct, startDelta = 0.15, ceilingDelta = 0.10, ceilingRub) {
    const average = rubles(averageRub);
    const start = rubles(average * (1 + startDelta));
    let ceiling;
    if (ceilingRub === null) {
      // Средней ATI нет: цена не растёт и не опускается.
      ceiling = start;
    } else if (ceilingRub == null) {
      ceiling = rubles(average * (1 + ceilingDelta));
    } else {
      ceiling = rubles(Number(ceilingRub));
    }
    return { average, stepPct, start, ceiling };
  }

  function ladderPrice(ladder, steps) {
    const grown = ladder.start + ladder.average * (ladder.stepPct / 100) * steps;
    const price = grown >= ladder.ceiling ? Math.trunc(ladder.ceiling) : rubles(grown);
    return Math.max(ladder.start, price);
  }

  /* --- себестоимость (runner._cost / _empty_cost) --- */

  function loadedCost(costPerKm, km) {
    return rubles(costPerKm * km);
  }

  function emptyCost(rubPerKm, deadheadKm) {
    if (deadheadKm <= 0) return 0;
    return rubles(rubPerKm * deadheadKm);
  }

  /* --- время: рабочие часы с момента появления груза --- */

  function makeClock({ dayStartMin, dayEndMin, cutoffMin, appearMin }) {
    const dayHours = (dayEndMin - dayStartMin) / 60;
    const offset = Math.min(Math.max(0, (appearMin - dayStartMin) / 60), dayHours);
    const eps = 1e-9;
    function split(t) {
      let total = offset + t;
      let day = Math.floor((total + eps) / dayHours);
      let inDay = total - day * dayHours;
      if (inDay < 0) inDay = 0;
      return { day, inDay };
    }
    /* Момент ровно на границе дня, до которого машина доехала, — это 18:00 прошлого дня, не утро:
     * add_work с остатком ровно до конца дня возвращает конец дня. Старт в t = 0 границей не считается. */
    function atDayEnd(t) {
      const { day, inDay } = split(t);
      return day > 0 && inDay < eps && t > eps;
    }
    return {
      dayHours,
      offset,
      split,
      atDayEnd,
      /* Можно ли открыть диалог: до конца дня больше dialog_cutoff_min. */
      dialogsAllowed(t) {
        const { inDay } = split(t);
        return dayHours - inDay > cutoffMin / 60 + eps;
      },
      /* Ближайшее утро после t, в часах от появления. Это же — конец дня, в котором лежит t. */
      nextMorning(t) {
        const { day } = split(t);
        return (day + 1) * dayHours - offset;
      },
      /* Минуты от полуночи и номер дня для подписи. На границе дня, если dayEnd,
       * это 18:00 прошлого дня — тот же смысл, что у calendarHours. */
      wall(t, dayEnd = false) {
        let { day, inDay } = split(t);
        if (dayEnd && atDayEnd(t)) {
          day -= 1;
          inDay = dayHours;
        }
        return { day, minutes: Math.round(dayStartMin + inDay * 60) };
      },
      /* Рабочих часов до конца этих суток. */
      room(t) {
        const { inDay } = split(t);
        return Math.max(0, dayHours - inDay);
      },
      /* Календарные часы от полуночи дня появления: ночи возвращаются. Момент на границе дня
       * читается как 18:00 прошлого дня, если atDayEnd, иначе как 08:00 следующего. */
      calendarHours(t, dayEnd = false) {
        let { day, inDay } = split(t);
        if (dayEnd && atDayEnd(t)) {
          day -= 1;
          inDay = dayHours;
        }
        return day * 24 + dayStartMin / 60 + inDay;
      },
    };
  }

  /** План плеча в рабочих часах с момента, когда машина свободна (sim/planner.plan_trip):
   *  порожний подгон, стоянка на погрузке целиком в одни сутки (не влезает — утром), путь,
   *  разгрузка в те же сутки, что приезд (окно короче — кончается концом дня; приезд ровно
   *  в конец дня — разгружать негде, стоянка кончается тут же, как в same_day_unload). */
  function planLeg(clock, freeAt, { deadheadKm, loadedKm, speedKmh, dwellHours }) {
    const speed = Number(speedKmh);
    const kmh = Number.isFinite(speed) && speed > 0 ? speed : 70;
    const dwell = Math.min(Math.max(0, Number(dwellHours) || 0), clock.dayHours);
    const arrivePickup = freeAt + Math.max(0, deadheadKm) / kmh;
    let loadStart = arrivePickup;
    if (dwell > 0 && clock.room(loadStart) + 1e-9 < dwell) loadStart = clock.nextMorning(loadStart);
    const loadEnd = loadStart + dwell;
    const arriveDest = loadEnd + Math.max(0, loadedKm) / kmh;
    const unloadRoom = clock.atDayEnd(arriveDest) ? 0 : clock.room(arriveDest);
    const unloadEnd = arriveDest + (dwell > 0 ? Math.min(dwell, unloadRoom) : 0);
    return { freeAt, arrivePickup, loadStart, loadEnd, arriveDest, unloadEnd, deadheadKm, loadedKm };
  }

  function truckMargin(input, idleHours, negotiate) {
    const t = input.tuning;
    const direction = directionMargin(input.origin, input.dest, input.home, t.home_direction_margin);
    const relief = idleRelief(idleHours, t.idle_margin_discount);
    const chain = chainMargin(input.awayTrips, t.chain_surcharge);
    const raw = direction - relief + chain;
    const clamped = carrierMargin({
      direction,
      idleHours,
      awayTrips: input.awayTrips,
      idleDiscount: t.idle_margin_discount,
      chainSurcharge: t.chain_surcharge,
    });
    const concession = negotiate ? t.concession_step : 0;
    return { direction, relief, chain, raw, clamped, concession, margin: clamped - concession };
  }

  /* Один груз, одна ТК, одна машина. Время — рабочие часы с появления груза.
   *
   * input: avg, km, deadheadKm, costPerKm, emptyRubPerKm, origin, dest, home, tuning,
   *   idle0, awayTrips, stepPct, ladderStepHours, channel ("forwarder" | "own"),
   *   policy {margin_pct, margin_floor_pct, margin_cut_after_min, margin_cut_points, next_round_hours},
   *   startMargin, dayStartMin, dayEndMin, cutoffMin, appearMin, speedKmh,
   *   expireDays, startDelta, ceilingDelta, ceilingRub, boardMinutes, sampleMinutes
   *
   * ceilingRub — потолок соло в рублях (макс средних ATI × 1,10). null — средней нет,
   * цена не растёт. Поле не передано — потолок считается как средняя × (1 + ceilingDelta);
   * по умолчанию delta 0,10 — как наценка потолка соло 10 % в настройках.
   *
   * shift — поправка плеча на ценность города (rules.position_shift), ₽; по умолчанию 0.
   * ТК сравнивает с порогом машины оценку = ставка + поправка, а называет порог − поправка,
   * не ниже нуля (carrier._rate_plans, _direct_rate_detail). Поправка — оценка, не деньги:
   * в ставку сделки и прибыль она не входит.
   *
   * boardMinutes — окно вариантов ТК: если ставка не проходит мгновенное «Готов», ТК отвечает,
   * когда окно закроется (в прогоне длина случайная, carrier_offer_window_min..max).
   * Груз снимается в момент horizon: _refresh ставит expired при now >= expire_at раньше,
   * чем агенты бронируют, поэтому сделка возможна только строго до этого момента.
   *
   * Окна погрузки нет: погрузить груз можно до снятия (expire_days рабочих суток от появления).
   * Стоянка load_unload_hours идёт после приезда и в срок снятия не входит: машина успевает,
   * если порожний подгон с момента сделки доезжает к этому сроку (planner.plan_trip).
   */
  function simulate(input) {
    const clock = makeClock(input);
    const dayHours = clock.dayHours;
    const horizon = input.expireDays * dayHours;
    const loaded = loadedCost(input.costPerKm, input.km);
    const empty = emptyCost(input.emptyRubPerKm, input.deadheadKm);
    const cost = loaded + empty;
    const speed = Number(input.speedKmh);
    const kmh = Number.isFinite(speed) && speed > 0 ? speed : 70;
    const deadheadHours = input.deadheadKm > 0 ? input.deadheadKm / kmh : 0;
    const latestDeal = horizon - deadheadHours;
    const negotiate = input.channel === "forwarder";
    const shift = Number(input.shift) || 0;
    const floor = input.policy.margin_floor_pct;
    const stepH = input.ladderStepHours;
    const ceilingRub = Object.prototype.hasOwnProperty.call(input, "ceilingRub") ? input.ceilingRub : undefined;
    const ladder = input.avg == null ? null : makeLadder(
      input.avg,
      input.stepPct,
      input.startDelta,
      input.ceilingDelta == null ? 0 : input.ceilingDelta,
      ceilingRub,
    );

    const price = (t) => (ladder ? ladderPrice(ladder, Math.floor((t + 1e-9) / stepH)) : null);
    const marginAt = (t) => truckMargin(input, input.idle0 + t, negotiate);
    /* Порог машины без поправки и то, что ТК называет и с чем сравнивает ставку: порог − поправка. */
    const base = (t) => minimumRate(cost, marginAt(t).margin);
    const threshold = (t) => Math.max(0, base(t) - shift);
    const instant = (t) => Math.max(0, minimumRate(cost, marginAt(t).margin + INSTANT_MARGIN_EXTRA) - shift);
    const clears = (rate, margin) => passesMargin(rate + shift, cost, margin);
    const fits = (t) => t <= latestDeal + 1e-9;
    const open = (t) => t < horizon - 1e-9;
    const boardHours = Math.max(0, Number(input.boardMinutes) || 0) / 60;

    let quote = null;
    let deal = null;
    let failure = null;
    let cutAt = null;
    const waits = [];

    if (!ladder) {
      if (negotiate) {
        failure = { kind: "gap" };
      } else if (!fits(0)) {
        failure = { kind: "late", t: 0 };
      } else {
        deal = { t: 0, rate: 0, price: 0, instant: true };
      }
    } else if (negotiate) {
      /* Ставка ушла в offerAt. «Готов» — сразу или когда закроется окно вариантов; сделка — в этот момент
       * по цене груза на нём. Срок снятия и подгон перепроверяются на момент «Готов». Окно, которое
       * не закрылось до конца дня, обрывается в 18:00; утром экспедитор шлёт ставку следующим раундом
       * через next_round_hours (приближение: ставка та же). */
      const settle = (offerAt, rate) => {
        let at = offerAt;
        let retries = 0;
        const collectHours = Math.max(0, Number(input.policy.forwarder_collect_min ?? 30)) / 60;
        for (;;) {
          if (!clock.dialogsAllowed(at)) at = clock.nextMorning(at);
          if (!open(at)) return { failure: { kind: "expired", t: horizon } };
          if (!fits(at)) return { failure: { kind: "late", t: at } };
          // За ожидание минимум может вырасти (отрицательная скидка за простой).
          // ТК отклоняет старую ставку и называет новый минимум.
          const current = threshold(at);
          if (rate < current) {
            rate = current;
            waits.push({ t: at, kind: "requote", rate });
          }
          if (offerRate(price(at), floor) < rate) {
            if (input.stepPct <= 0 || offerRate(ladder.ceiling, floor) < rate) {
              return { failure: { kind: "never", t: at } };
            }
            at = (Math.floor((at + 1e-9) / stepH) + 1) * stepH;
            continue;
          }
          const now = clears(rate, marginAt(at).margin + INSTANT_MARGIN_EXTRA);
          const ready = now ? at : at + boardHours;
          const close = clock.nextMorning(at);
          const timeout = at + collectHours;
          if (!now && timeout < ready - 1e-9 && timeout < close - 1e-9) {
            waits.push({ t: timeout, kind: "timeout", rate });
            retries += 1;
            at = timeout + Math.max(1 / 60, input.policy.next_round_hours);
            continue;
          }
          if (now || ready < clock.nextMorning(at) - 1e-9) {
            if (!open(ready)) return { failure: { kind: "expired", t: horizon } };
            if (!fits(ready)) return { failure: { kind: "late", t: ready } };
            if (!clears(rate, marginAt(ready).margin)) {
              at = ready;
              retries += 1;
              continue;
            }
            return { deal: { t: ready, offerAt: at, rate, price: price(ready), instant: now, retries } };
          }
          waits.push({ t: close, kind: "day_end", rate });
          retries += 1;
          at = clock.nextMorning(at) + input.policy.next_round_hours;
        }
      };
      const t1 = clock.dialogsAllowed(0) ? 0 : clock.nextMorning(0);
      if (!open(t1)) {
        failure = { kind: "expired", t: horizon };
      } else if (!fits(t1)) {
        failure = { kind: "late", t: t1 };
      } else {
        const q = threshold(t1);
        const c1 = offerRate(price(t1), floor);
        quote = { t: t1, rate: q, ceiling: c1, price: price(t1), margin: marginAt(t1), accepted: q <= c1 };
        let offerAt = null;
        if (q <= c1) {
          offerAt = t1;
        } else {
          if (input.startMargin > floor) {
            /* Максимум экспедитора ушёл и получил «низкая ставка»: через margin_cut_after_min маржа раунда падает. */
            cutAt = t1 + input.policy.margin_cut_after_min / 60;
          }
          for (let k = Math.floor((t1 + 1e-9) / stepH) + 1; k * stepH < horizon - 1e-9; k += 1) {
            let t = k * stepH;
            if (offerRate(ladderPrice(ladder, k), floor) < q) continue;
            if (!clock.dialogsAllowed(t)) t = clock.nextMorning(t);
            offerAt = t;
            break;
          }
          if (offerAt === null || !open(offerAt)) {
            const capped = offerRate(ladder.ceiling, floor) < q || input.stepPct <= 0;
            failure = { kind: capped ? "never" : "expired", t: horizon };
            offerAt = null;
          }
        }
        if (offerAt !== null) {
          const result = settle(offerAt, q);
          deal = result.deal || null;
          failure = result.failure || null;
        }
      }
    } else {
      /* Свой груз ТК: каждый проход сравнивает текущую цену с порогом машины (без шага уступки). */
      let found = null;
      for (let minute = 0; minute < Math.round(horizon * 60); minute += 1) {
        const t = minute / 60;
        if (!fits(t)) break;
        if (clears(price(t), marginAt(t).margin)) {
          found = t;
          break;
        }
      }
      if (found === null) {
        const lastFit = Math.min(horizon, Math.max(0, latestDeal));
        const last = Math.max(0, horizon - 1 / 60);
        const reachable = clears(price(last), marginAt(last).margin);
        failure = latestDeal < horizon && reachable ? { kind: "late", t: lastFit } : { kind: "never", t: horizon };
      } else {
        deal = { t: found, rate: price(found), price: price(found), instant: true };
      }
    }
    if (deal) {
      deal.cost = cost;
      deal.loaded = loaded;
      deal.empty = empty;
      deal.carrierProfit = deal.rate - cost;
      deal.forwarderProfit = negotiate ? deal.price - deal.rate : 0;
      deal.margin = marginAt(deal.t);
      /* Оценка, по которой ТК приняла ставку: деньги плюс поправка за положение машины. */
      deal.shift = shift;
      deal.decision = deal.rate + shift;
    }

    /* Ставка раунда экспедитора: цена × (1 − маржа). Снижение маржи — один раз, через
     * margin_cut_after_min после отказа «низкая ставка», не ниже пола. */
    const cutMargin = reduceMargin(input.startMargin, input.policy.margin_cut_points, floor);
    const roundRate = (t) => {
      if (!ladder) return null;
      const m = cutAt !== null && t + 1e-9 >= cutAt ? cutMargin : input.startMargin;
      return offerRate(price(t), m);
    };

    const sampleStep = (input.sampleMinutes || 5) / 60;
    const samples = [];
    for (let i = 0; !input.noSamples && i * sampleStep <= horizon + 1e-9; i += 1) {
      const t = Math.min(horizon, i * sampleStep);
      samples.push(sampleAt(t));
    }
    function sampleAt(t) {
      const m = marginAt(t);
      return {
        t,
        price: price(t),
        ceiling: ladder ? offerRate(price(t), floor) : null,
        round: roundRate(t),
        threshold: threshold(t),
        base: base(t),
        instant: instant(t),
        cost,
        margin: m,
        idle: input.idle0 + t,
      };
    }

    return {
      waits,
      horizon,
      sampleStep,
      dayHours,
      clock,
      ladder,
      cost,
      loaded,
      empty,
      shift,
      deadheadHours,
      latestDeal,
      quote,
      deal,
      failure,
      cutAt,
      cutMargin,
      startMargin: input.startMargin,
      floor,
      samples,
      sampleAt,
      marginAt,
      price,
      threshold,
      base,
      instant,
    };
  }

  const api = {
    INSTANT_MARGIN_EXTRA,
    rubles,
    offerRate,
    startingMarginPct,
    reduceMargin,
    directionMargin,
    idleRelief,
    chainMargin,
    secondLegAwayTrips,
    carrierMargin,
    passesMargin,
    minimumRate,
    combinedMarginClears,
    roundPairAllowed,
    minimumCombinedRate,
    minimumSecondLegRate,
    positionShift,
    ROUTE_DAY_STEP,
    ROUTE_EMPTY_STEP,
    routeScore,
    minimumDayRate,
    dayNorm,
    planLeg,
    makeLadder,
    ladderPrice,
    loadedCost,
    emptyCost,
    makeClock,
    truckMargin,
    simulate,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.MarginModel = api;
})(typeof window !== "undefined" ? window : globalThis);

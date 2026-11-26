"""User-controlled receipt facts and two savings routes."""
from datetime import date, timedelta
import re
import streamlit as st
from receipt_extraction.insights import facts,project_spending,eligible_meals,dining_savings
from frontend.landing import load_catalog
from menu_comparison.catalog import configured_sources
from menu_comparison.restaurant import restaurants,restaurant_items,restaurant_label,table_rows,PROVIDERS
from frontend.theme import section_header


def money(cents): return f"${cents/100:,.2f}"

def label(o):
    total=money(o["total_cents"]) if o.get("total_cents") is not None else "Unknown total"
    return f"{o.get('order_date') or 'Unknown date'} | {o.get('restaurant') or 'Unknown restaurant'} | {total} | {o['order_id'][:6]}"


def _provider_key(value):
    normalized=(value or "").casefold().replace(" ","")
    if "uber" in normalized:
        return "ubereats"
    if "door" in normalized:
        return "doordash"
    return None


def _restaurant_key(value, grouped):
    normalized=(value or "").casefold().strip()
    if not normalized:
        return None
    for key, sources in grouped.items():
        candidates={restaurant_label(sources).casefold()}
        candidates.update(source.get("expected_heading","").casefold() for source in sources)
        if any(normalized in candidate or candidate in normalized for candidate in candidates if candidate):
            return key
    return None


def optimal_savings(orders, sources, menus):
    """Estimate savings using current prices without guessing ambiguous matches."""
    grouped=restaurants(sources)
    savings=0
    comparable_lines=0
    for order in orders:
        restaurant=_restaurant_key(order.get("restaurant"),grouped)
        provider=_provider_key(order.get("provider"))
        if restaurant is None:
            continue
        menu_items=restaurant_items(grouped[restaurant],menus)
        for item in order.get("items",[]):
            name=(item.get("name") or "").strip().casefold()
            matches=[menu_item for menu_item in menu_items
                     if menu_item["name"].casefold()==name and menu_item["comparable"]]
            if not matches:
                cleaned = re.sub(r"^\d+\s*x\s*", "", name).strip()
                cleaned = re.sub(r"\s*\([^)]*\)$", "", cleaned).strip()
                if cleaned and cleaned != name:
                    matches=[menu_item for menu_item in menu_items
                             if menu_item["name"].casefold()==cleaned and menu_item["comparable"]]
            if len(matches)!=1:
                continue
            menu_item=matches[0]
            prices=[menu_item["entries"][platform]["price_cents"] for platform in ("ubereats","doordash")]
            selected_provider=provider
            if selected_provider is None:
                receipt_price=item.get("price_cents")
                matching_platforms=[platform for platform in ("ubereats","doordash")
                                    if receipt_price == menu_item["entries"][platform]["price_cents"]]
                if len(matching_platforms)==1:
                    selected_provider=matching_platforms[0]
                elif len(matching_platforms)==2:
                    comparable_lines+=1
                    continue
            if selected_provider not in ("ubereats","doordash"):
                continue
            quantity=item.get("quantity") or 1
            savings+=max(0,menu_item["entries"][selected_provider]["price_cents"]-min(prices))*quantity
            comparable_lines+=1
    return {"savings_cents": savings, "comparable_lines": comparable_lines}


def render_optimal_savings(orders):
    sources=configured_sources()
    try:
        menus=load_catalog(sources)
    except Exception:
        st.info("We couldn't calculate an optimal-order total right now. Your receipt data is still available below.")
        return
    result=optimal_savings(orders,sources,menus)
    st.subheader("Your optimal-order opportunity")
    if not result["comparable_lines"]:
        st.info("A side-by-side comparison isn't available yet because your receipt items weren't found on both Uber Eats and DoorDash menus for this restaurant. Once both platforms carry the items, your optimal savings will appear here!")
        st.caption("This is how much you could've saved if you checked Crumbs and ordered optimally each time. It might not be much, but it's free money...")
        return
    st.metric("Could have saved with today's prices",money(result["savings_cents"]))
    st.write("This is how much you could've saved if you checked Crumbs and ordered optimally each time. It might not be much, but it's free money...")
    st.caption(f"Based on {result['comparable_lines']} comparable receipt line{'s' if result['comparable_lines'] != 1 else ''}; fees, taxes, tips, promotions and historic price changes are excluded.")
    if result["savings_cents"]==0:
        st.success("Congratulations — your comparable orders were already at the best available menu price.")


def keep_same(orders):
    st.write("Pick an item and see how you could save.")
    st.caption("Choose a food item from your receipts to compare today's saved Uber Eats and DoorDash menu prices at its restaurant.")
    sources=configured_sources()
    try:
        menus=load_catalog(sources)
    except Exception:
        st.info("Current comparison prices are temporarily unavailable. Try again later.")
        return
    grouped=restaurants(sources)
    restaurant_keys=list(grouped)
    if not restaurant_keys:
        st.info("No restaurant menus are available for comparison yet.")
        return
    item_counts={}
    item_restaurants={}
    for order in orders:
        for item in order.get("items",[]):
            name=(item.get("name") or "").strip()
            if not name:
                continue
            item_key=name.casefold()
            item_counts[item_key]=item_counts.get(item_key,0)+1
            item_restaurants.setdefault(item_key,{})
            restaurant_name=(order.get("restaurant") or "").casefold()
            item_restaurants[item_key][restaurant_name]=item_restaurants[item_key].get(restaurant_name,0)+1
    if not item_counts:
        st.info("No food items were visible in the confirmed receipts.")
        return
    item_keys=sorted(item_counts,key=lambda key:(-item_counts[key],key))
    if st.session_state.get("same_food_item") not in item_keys:
        st.session_state["same_food_item"]=item_keys[0]
    selected_item=st.selectbox(
        "Food item",
        item_keys,
        format_func=lambda key: next(
            (item.get("name") for order in orders for item in order.get("items",[])
             if (item.get("name") or "").strip().casefold()==key),
            key,
        ) + f" ({item_counts[key]} receipt line{'s' if item_counts[key] != 1 else ''})",
        key="same_food_item",
    )
    extracted_names=item_restaurants.get(selected_item,{})
    matched_restaurant = None
    for name in extracted_names:
        matched_restaurant = _restaurant_key(name, grouped)
        if matched_restaurant:
            break
    if not matched_restaurant:
        for key in restaurant_keys:
            label_text = restaurant_label(grouped[key]).casefold()
            if any(name and (name in label_text or label_text in name) for name in extracted_names):
                matched_restaurant = key
                break
    if not matched_restaurant:
        matched_restaurant = restaurant_keys[0]
    restaurant = matched_restaurant
    st.session_state["same_restaurant"] = restaurant
    st.write(f"**Restaurant:** {restaurant_label(grouped[restaurant])}")
    menu_items=restaurant_items(grouped[restaurant],menus)
    exact=[menu_item for menu_item in menu_items if menu_item["name"].casefold()==selected_item]
    if not exact:
        cleaned = re.sub(r"^\d+\s*x\s*", "", selected_item).strip()
        cleaned = re.sub(r"\s*\([^)]*\)$", "", cleaned).strip()
        if cleaned and cleaned != selected_item:
            exact = [menu_item for menu_item in menu_items if menu_item["name"].casefold() == cleaned]
    if not exact:
        st.info("A side-by-side comparison is not available because this item wasn't found on both delivery websites' menus for this restaurant. We need listings from both Uber Eats and DoorDash to compare prices!")
        return
    choice=exact[0]
    if not choice["comparable"]:
        present = [PROVIDERS[p] for p in ("ubereats", "doordash") if p in choice.get("entries", {})]
        missing = [PROVIDERS[p] for p in ("ubereats", "doordash") if p not in choice.get("entries", {})]
        if missing:
            st.info(f"A side-by-side comparison is not available because '{choice['name']}' was only found on {', '.join(present)}, and not on {', '.join(missing)}. We need the item listed on both websites to show savings!")
        else:
            st.info(f"A side-by-side comparison is not available because '{choice['name']}' has differing size or variant options across platforms.")
        st.dataframe(table_rows([choice]),hide_index=True,width="stretch")
        return
    st.dataframe(table_rows([choice]),hide_index=True,width="stretch")
    prices=[choice["entries"][platform]["price_cents"] for platform in ("ubereats","doordash")]
    if prices[0]==prices[1]:
        st.info("They're the same price. Recommendation: choose the platform where you have rewards or a subscription, or check back later.")
        return
    provider=st.selectbox("Platform used for this order",["Select platform","ubereats","doordash"],key="same_provider")
    if provider!="Select platform":
        quantity_args={"min_value": 1, "max_value": 100, "key": "same_quantity"}
        if "same_quantity" not in st.session_state:
            quantity_args["value"]=1
        quantity=st.number_input("Quantity ordered",**quantity_args)
        savings=(choice["entries"][provider]["price_cents"]-min(prices))*quantity
        st.metric("Potential savings",money(savings) if savings >= 0 else "No savings")


def render(orders):
    section_header("YOUR CRUMB TRAIL", "Your ordering facts", "See the little patterns behind your delivery spending.")
    if not orders:
        st.info("No confirmed orders found.")
        return
    known=[o for o in orders if o.get("currency")=="USD" and o.get("total_cents") is not None]
    st.metric("Included orders",len(orders))
    st.metric("Known USD spending",money(sum(o["total_cents"] for o in known)))
    if len(known)!=len(orders): st.caption(f"Spending excludes {len(orders)-len(known)} orders with unknown totals or non-USD currency.")
    summary=facts(orders)
    for title,key in (("Most common meals","meals"),("Favorite restaurants","restaurants"),("Most popular days to order","days")):
        st.write("**"+title+"**")
        if summary[key]: st.dataframe([{"Name":name,"Orders":count} for name,count in summary[key][:5]],hide_index=True)
        else: st.caption("Not enough visible information in these screenshots.")
    st.caption("Meals count orders containing that item, not portions. Weekdays use dated orders only. These facts describe your included screenshots, not all your purchases.")
    section_header("START SAVING", "Put your orders in perspective", "Tell us how these screenshots compare with your usual habits before exploring savings.")
    habit_args={"options": ["Yes", "Usually more", "Usually less"],
                "help": "Usually more/less means you normally order more/less often than shown here.",
                "key": "ordering_habit"}
    if "ordering_habit" not in st.session_state:
        habit_args["index"]=None
    habit=st.radio("Do these screenshots reflect your normal ordering habits?",**habit_args)
    if habit is None:
        return
    render_optimal_savings(orders)
    usual=None
    if habit!="Yes":
        st.caption("Usually more/less means your normal ordering frequency compared with these screenshots. Enter a frequency so we do not guess the adjustment.")
        usual_args={"min_value": 0.0, "step": 0.5, "key": "usual_weekly"}
        if "usual_weekly" not in st.session_state:
            usual_args["value"]=2.0
        usual=st.number_input("Usual orders per week",**usual_args)
    calc_orders = [o for o in orders if o.get("currency") == "USD" and o.get("total_cents") is not None]
    raw_dates = [o["order_date"] for o in calc_orders if o.get("order_date")]
    dates = [date.fromisoformat(d) if isinstance(d, str) else d for d in raw_dates]
    if calc_orders:
        st.subheader("Estimated spending")
        total_spent = sum(o["total_cents"] for o in calc_orders)
        avg_order = total_spent / len(calc_orders)
        if dates and max(dates) != min(dates):
            span_days = max(1, (max(dates) - min(dates)).days)
        else:
            span_days = 7

        if habit != "Yes" and usual is not None:
            daily_rate = (avg_order * usual) / 7.0
            weekly_orders_display = usual
        else:
            daily_rate = total_spent / span_days
            weekly_orders_display = (len(calc_orders) / span_days) * 7.0

        est_weekly_cents = int(round(daily_rate * 7))
        est_monthly_cents = int(round(daily_rate * 30))

        col1, col2 = st.columns(2)
        col1.metric("Estimated weekly spending", money(est_weekly_cents))
        col2.metric("Estimated monthly spending", money(est_monthly_cents))

        freq_caption = f"averaging {weekly_orders_display:.1f} orders/week ({money(int(round(daily_rate)))}/day)"
        if dates and max(dates) != min(dates):
            st.caption(f"Estimated from your average order of {money(int(round(avg_order)))} across the {span_days}-day distance between your orders ({freq_caption}).")
        else:
            st.caption(f"Estimated from your average order of {money(int(round(avg_order)))} ({freq_caption}).")

        with st.expander("Estimate your spending for any custom dates"):
            st.caption("Choose any two dates to estimate your total spending over that timeframe based on your order average.")
            c_col1, c_col2 = st.columns(2)
            default_c_start = date.today()
            default_c_end = date.today() + timedelta(days=14)
            c_start = c_col1.date_input("Start date", value=default_c_start, key="custom_period_start")
            c_end = c_col2.date_input("End date", value=default_c_end, key="custom_period_end")
            if c_end < c_start:
                st.warning("End date must be on or after start date.")
            else:
                span_between_days = (c_end - c_start).days
                expected_spend_cents = int(round(daily_rate * span_between_days))
                st.metric("Total expected spending", money(expected_spend_cents))
                weeks_between = span_between_days / 7.0
                if span_between_days % 7 == 0 and span_between_days > 0:
                    weeks_int = int(span_between_days / 7)
                    st.caption(f"Calculated across {weeks_int} week{'s' if weeks_int != 1 else ''} ({span_between_days} days) between {c_start.strftime('%b %d, %Y')} and {c_end.strftime('%b %d, %Y')} at {money(est_weekly_cents)}/week.")
                elif span_between_days > 0:
                    st.caption(f"Calculated across {span_between_days} days ({weeks_between:.1f} weeks) between {c_start.strftime('%b %d, %Y')} and {c_end.strftime('%b %d, %Y')} based on your average {money(est_weekly_cents)}/week.")
                else:
                    st.caption("Same date selected (0 days distance).")
    render_savings(orders)


@st.fragment
def render_savings(orders):
    from frontend.state import preserve_controls
    preserve_controls(savings_only=True)
    section_header("ONE MORE CRUMB", "How would you like to save?", "Choose one small change for your next order.")
    if st.button("Keep the same",use_container_width=True): st.session_state.savings_route="same"
    if st.button("Make a small change",use_container_width=True): st.session_state.savings_route="change"
    st.caption("• **Keep the same:** Order the exact same meal, but switch to whichever delivery app is cheaper.\\n• **Make a small change:** Skip delivery fees entirely by taking a walk to the dining hall instead.")
    route=st.session_state.get("savings_route")
    if route=="same": keep_same(orders)
    if route=="change":
        st.subheader("Swap delivery for a trip to the dining hall")
        st.write("Delivery fees, service charges, and tips add up fast. See how much money stays in your bank account if you choose to take a walk to the dining hall instead of ordering delivery.")
        meals=eligible_meals(orders)
        if not meals:
            st.info("No delivery orders over $10 were found in your receipts to compare with dining hall meals.");return

        habit = st.session_state.get("ordering_habit")
        usual = st.session_state.get("usual_weekly")
        calc_orders = [o for o in orders if o.get("currency") == "USD" and o.get("total_cents") is not None]
        raw_dates = [o["order_date"] for o in calc_orders if o.get("order_date")]
        dates = [date.fromisoformat(d) if isinstance(d, str) else d for d in raw_dates]

        if habit != "Yes" and usual is not None:
            weekly_order_rate = float(usual)
        elif dates and max(dates) != min(dates):
            span_days = max(1, (max(dates) - min(dates)).days)
            weekly_order_rate = (len(calc_orders) / span_days) * 7.0
        else:
            weekly_order_rate = float(len(calc_orders))

        avg_weekly_orders = int(round(weekly_order_rate))
        if avg_weekly_orders < 1:
            st.info("You hardly order out anyways! There's not too much to save here.")
            return

        st.caption(f"We found {len(meals)} delivery order{'s' if len(meals) != 1 else ''} over $10 (full meals, excluding quick drinks or snacks).")
        plan=st.radio("Do you have a campus dining-hall meal plan?",["Yes","No"],index=None,key="meal_plan")
        if plan is None: return
        st.caption("Meal plan: $0 additional cost per meal (uses your prepaid campus swipes)." if plan=="Yes" else "No meal plan: assumes $19 per dining-hall meal entry.")
        slider_args={"min_value": 0, "max_value": avg_weekly_orders, "key": "meal_swaps"}
        if "meal_swaps" not in st.session_state:
            slider_args["value"]=avg_weekly_orders
        elif st.session_state["meal_swaps"] > avg_weekly_orders:
            st.session_state["meal_swaps"] = avg_weekly_orders
        count=st.slider("How many delivery meals per week would you replace with a trip to the dining hall?",**slider_args)
        avg_meal_cents = sum(o["total_cents"] for o in meals) / len(meals)
        dining_cost_cents = 0 if plan == "Yes" else 1900
        savings_per_meal = avg_meal_cents - dining_cost_cents
        weekly_savings_cents = int(round(count * savings_per_meal))
        if count > 0:
            if plan == "Yes":
                if count == avg_weekly_orders:
                    st.write(f"If you replaced your average of **{count}** meal{'s' if count != 1 else ''} ordered out with dining hall meals, you'd save an average **{money(weekly_savings_cents)}** every week!")
                else:
                    st.write(f"If you replaced **{count}** of your average {avg_weekly_orders} weekly delivery meals with dining hall meals, you'd save an average **{money(weekly_savings_cents)}** every week!")
            else:
                if weekly_savings_cents >= 0:
                    if count == avg_weekly_orders:
                        st.write(f"If you replaced your average of **{count}** meal{'s' if count != 1 else ''} ordered out with dining hall meals, you'd save an average **{money(weekly_savings_cents)}** every week compared to dining hall guest entry ($19/meal).")
                    else:
                        st.write(f"If you replaced **{count}** of your average {avg_weekly_orders} weekly delivery meals with dining hall meals, you'd save an average **{money(weekly_savings_cents)}** every week compared to dining hall guest entry ($19/meal).")
                else:
                    st.write(f"Replacing **{count}** weekly delivery meal{'s' if count != 1 else ''} with $19 dining hall guest entries would cost an extra **{money(abs(weekly_savings_cents))}** every week compared to ordering out.")
        else:
            st.write("No meals replaced. Adjust the slider to see how much you could save each week.")
        st.metric("Estimated weekly savings" if weekly_savings_cents >= 0 else "Estimated weekly extra cost", money(abs(weekly_savings_cents)))
        st.caption(f"Calculated using your average delivery order cost of {money(int(round(avg_meal_cents)))} (including delivery fees, service fees, and tips). Each trip to the dining hall replaces one delivery order per week.")

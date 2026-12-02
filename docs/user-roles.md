# POS User Roles / အသုံးပြုသူ အခန်းကဏ္ဍများ

Bilingual guide to what each login role can do in the current Restaurant POS.  
လက်ရှိ POS မှာ role တစ်ခုချင်း ဘာလုပ်နိုင်လဲ — အင်္ဂလိပ် / မြန်မာ။

> Roles in the system: **root**, **admin**, **cashier**, **waiter**, **account**.  
> စနစ်ထဲရှိ role များ: **root**, **admin**, **cashier**, **waiter**, **account**။  
> There is **no kitchen login role** yet (kitchen = printer route only).  
> **Kitchen user login မရှိသေး** (kitchen ဆိုတာ printer လမ်းကြောင်းသာ)။

---

## Quick comparison / အကျဉ်းချုပ် ဇယား

| Task / အလုပ် | Waiter | Cashier | Admin | Root | Account |
|--------------|:------:|:-------:|:-----:|:----:|:-------:|
| Take / submit orders · အော်ဒါတင် | ✅ | ✅* | ✅* | ✅* | ❌ |
| Mark served · စားပြီးပြီ မှတ် | ✅ | ✅* | ✅* | ✅* | ❌ |
| Cancel after submit · တင်ပြီး cancel | ❌ | ✅ | ✅ | ✅ | ❌ |
| Checkout / receive payment · ငွေရှင်း | ❌ | ✅ | ✅ | ✅ | ❌ |
| Toggle sold out · ရောင်းပြတ် ဖွင့်ပိတ် | ❌ | ✅ | ✅ | ✅ | ❌ |
| Set stock qty · ကျန် stock သတ်မှတ် | ❌ | ✅ | ✅ | ✅ | ❌ |
| Turn stock tracking on/off · stock ဖွင့်ပိတ် | ❌ | ❌ | ✅ | ✅ | ❌ |
| Menu / tables / printers / staff | ❌ | ❌ | ✅ | ✅ | ❌ |
| Order History (paid) · နေ့စဉ်ဘောက်ချာ | ❌ | ✅ | ✅ | ✅ | ✅ (read-only, 90 days) |
| Cancelled order history (full + partial) · cancel စာရင်း | ❌ | ✅ | ✅ | ✅ | ✅ (read-only, 90 days) |
| Voucher history + filter per cashier · cashier အလိုက် စစ် | ❌ | ✅ | ✅ | ✅ | ✅ (90 days) |
| Full sales reports · အစီရင်ခံစာ | ❌ | limited | ✅ | ✅ | ✅ |
| Create admin accounts · admin ဖန်တီး | ❌ | ❌ | ❌ | ✅ | ❌ |

\*Admin/root/cashier *can* use order APIs, but day-to-day floor ordering is the **waiter** screen.

---

## 1. Waiter · စားပွဲထိုး

**Login:** PIN → `/pin-login` → usually opens **Waiter** (`/waiter`)  
**ဝင်ရောက်ပုံ:** PIN → စားပွဲထိုး မျက်နှာပြင်

### Can do · လုပ်နိုင်သည်

- Select zone / table or start walk-in takeaway  
  စားပွဲရွေးခြင်း / walk-in ပါဆယ် စတင်ခြင်း  
- Build a cart, modifiers, notes; edit cart **before Submit**  
  အော်ဒါ cart တည်ဆောက်၊ မှတ်ချက်၊ **Submit မလုပ်ခင်** ပြင်/ဖယ်  
- **Submit** order (kitchen slip prints; each dine-in submit = new Order ID)  
  **Submit** တင်ခြင်း (kitchen slip ထွက်၊ dine-in တစ်ကြိမ်တင် = Order ID အသစ်)  
- Add more items: dine-in creates another Order on the same table; takeaway may append  
  ဖွင့်ထားသော အော်ဒါပေါ် ထပ်တင်ခြင်း  
- Mark line items **Served** / undo to pending  
  လိုင်းကို **Served** မှတ်ခြင်း / ပြန် pending  
- See remaining **stock** badge when tracking is on (read-only)  
  Stock tracking ဖွင့်ထားသော ပစ္စည်း၏ ကျန်အရေအတွက် **ကြည့်ရုံ**  
- Sticky “Ordering for” + Change table (no long scroll for table pick)  
  စားပွဲ context bar + စားပွဲပြောင်းခလုတ်  

### Cannot do · လုပ်၍မရ

- **Cancel** items after Submit (must ask cashier/admin)  
  Submit ပြီး **Cancel မရ** (cashier/admin ခေါ်ရမည်)  
- Checkout / take payment  
  ငွေရှင်းခြင်း  
- Change menu prices, enable stock tracking, manage users/tables/printers  
  စျေးနှုန်း / stock ဖွင့်ပိတ် / user·စားပွဲ·printer စီမံ  

---

## 2. Cashier · ငွေကိုင်

**Login:** PIN → `/pin-login` → **Counter** (`/counter`) — Billing focus  
**ဝင်ရောက်ပုံ:** PIN → Counter / ငွေရှင်း

### Can do · လုပ်နိုင်သည်

- Open occupied tables / active takeaways and **checkout** (cash, KPay, MMQR, split)  
  စားပွဲ/ပါဆယ် ဖွင့်ပြီး **ငွေရှင်း**  
- Issue cashier **receipt** (prints **voucher** `YYYYMMDD-NNNN` **and** `Order #<id>` — same id as kitchen)  
  ငွေရှင်း **ဘောက်ချာ** ထုတ်ခြင်း (voucher + kitchen နဲ့ တူသော `Order #`)  
- **Cancel Item** on the bill (submitted lines) before payment  
  ငွေမရှင်းခင် ဘောက်ချာပေါ်မှ **Cancel Item**  
- Toggle menu item **Available / Sold out**  
  မီနူး **ရရှိ/ရောင်းပြတ်** ဖွင့်ပိတ်  
- Set **stock qty** for items that already have tracking on  
  Tracking ဖွင့်ပြီးသား ပစ္စည်း၏ **ကျန် stock** သတ်မှတ်  
- **Order History** for the day (paid vouchers) + Excel export; **Find Order # / voucher** search  
  **နေ့စဉ် ဘောက်ချာ** (paid) + Excel + Order # / voucher **ရှာရန်**  
- Discount filters on paid history (order / item / any)  
  Discount ပါသော voucher filter  
- See today’s own checkout summary (dashboard limited view)  
  ယနေ့ ကိုယ်တိုင် ငွေရှင်း စုစုပေါင်း (ကန့်သတ်)  

### Cannot do · လုပ်၍မရ

- Turn **track stock** on/off (admin only)  
  Stock tracking **ဖွင့်/ပိတ်** မရ  
- Create/edit menu prices, categories, tables, printers, staff  
  မီနူးစျေး / စားပွဲ / printer / ဝန်ထမ်း စီမံ မရ  
- Full admin sales reports / item-sales admin reports panel  
  Admin အစီရင်ခံစာ အပြည့် မရ  

---

## 3. Admin · စီမံခန့်ခွဲသူ

**Login:** username + password → `/login` → **Counter**  
**ဝင်ရောက်ပုံ:** username/password → Counter

### Can do · လုပ်နိုင်သည်

Everything cashier can do for billing, **plus**:

- **Menu Management:** create/edit/delete items, categories, prices, parcel price, tax, discount, promote  
  မီနူး စီမံ (စျေး၊ ပါဆယ်၊ အခွန်၊ promote စသည်)  
- Enable/disable **stock tracking** and set stock qty  
  **Stock tracking** ဖွင့်ပိတ် + qty  
- **Menu Backup / Restore**  
  မီနူး backup ဆွဲ / ပြန်တင်  
- **Table / zone** management  
  စားပွဲ / zone  
- **Printers** and kitchen slip settings  
  Printer နှင့် kitchen slip ပုံစံ  
- Staff users: cashier, waiter, account (create / edit / PIN)  
  ဝန်ထမ်း (cashier, waiter, account)  
- **Reports:** sales, item-wise qty, staff, insights, cancellations summary  
  အစီရင်ခံစာများ (item sales အပါအဝင်)  
- **Order History:** paid **and Cancelled (full + partial)** — partial = paid voucher with some voided lines; detail lists kept + voided lines (who cancelled)  

  နေ့စဉ်ဘောက်ချာ + **Cancelled** စာရင်း (ကျန်တာ + cancel လုပ်ထားတာ၊ ဘယ်သူ cancel)  
- Cancel submitted items / help floor when waiter cannot cancel  
  Submit ပြီး cancel လုပ်ပေးခြင်း  

### Cannot do · လုပ်၍မရ

- Create/delete **other admin** accounts or manage **root** (that is root-only)  
  အခြား **admin** / **root** စီမံခြင်း (root သာ)  
- Some root-only screens (audit logs, admin governance)  
  Root သီးသန့် မျက်နှာပြင်အချို့  

---

## 4. Root · ပိုင်ရှင် / စနစ်အမြင့်ဆုံး

**Login:** username + password → `/login`  
**ဝင်ရောက်ပုံ:** username/password  

### Can do · လုပ်နိုင်သည်

- Everything **admin** can do  
  Admin လုပ်နိုင်သမျှ အားလုံး  
- Create / manage **admin** accounts  
  **Admin** အကောင့် ဖန်တီး / စီမံ  
- Root governance / audit log screens (as implemented)  
  Root စီမံ / audit  
- First bootstrap via `scripts/seed_root.py` on a new install  
  စနစ်အသစ်တွင် root ပထမဆုံး ထည့်ခြင်း  

---

## 5. Account · စာရင်း / အစီရင်ခံစာ

**Login:** PIN → reports-focused access  
**ဝင်ရောက်ပုံ:** PIN → အစီရင်ခံစာဘက်  

### Can do · လုပ်နိုင်သည်

- View **sales / period reports** (within account lookback limit, e.g. ~90 days)  
  ရောင်းအား / ကာလအစီရင်ခံစာ (ကာလကန့်သတ်ရှိ)  
- Browse **Order / Voucher / Cancelled** history on `/order-history` (read-only, last 90 days) and filter per cashier  
  Order / Voucher / Cancelled စာရင်း ကြည့်ခွင့် (ဖတ်ရုံ၊ ၉၀ ရက်) နှင့် cashier အလိုက် filter  
- Related dashboard report APIs allowed for account role  
  Account အတွက် ခွင့်ပြုထားသော report များ  

### Cannot do · လုပ်၍မရ

- Take orders, checkout, cancel, edit menu/stock/tables  
  အော်ဒါ / ငွေရှင်း / cancel / မီနူး စီမံ မရ  
- Manage staff or printers  
  ဝန်ထမ်း / printer မရ  

---

## Important floor rules / ကြမ်းပြင် စည်းမျဉ်း အရေးကြီးချက်များ

### Orders & cancel · အော်ဒါနှင့် cancel

| Stage | Waiter | Cashier / Admin |
|-------|--------|-----------------|
| Before Submit (cart) | Edit / remove freely · cart ပြင်လို့ရ | — |
| After Submit | No cancel · cancel မရ | Can cancel lines · လိုင်း cancel ရ |
| After payment (paid) | — | Cannot cancel paid order · paid ပြီး cancel မရ |

Kitchen paper slips already printed are **not** unprinted by the system — tell the kitchen by voice/phone if food must stop.  
Kitchen slip ထွက်ပြီးသားကို POS က စက္ကူပေါ်မှ မဖျက်ပါ — မီးဖိုချောင်ကို ပါးစပ်/ဖုန်းဖြင့် အသိပေးပါ။

### Stock · စတော့

- Decreases **only at checkout** (when bill is paid)  
  Stock က **ငွေရှင်းမှ** လျှော့သည်  
- Qty `0` → item auto sold out  
  `0` ရောက်ရင် အလိုအလျောက် ရောင်းပြတ်  
- Raising qty again does **not** auto-enable (turn Available on manually)  
  Stock တိုးတင်ရုံနှင့် အလိုအလျောက် Available မဖြစ်  
- **Linked submenu / add-on:** if the main menu item is In Stock **off**, that linked option cannot be ordered either (waiter shows Sold Out; server refuses). Unlinked options are unchanged. Turning the main item back on restores the link.  
  **Link လုပ်ထားသော submenu:** main ကို In Stock **ပိတ်**ရင် submenu အဖြစ်လည်း မမှာရ။ Link မရှိသော option များ မထိပါ။ Main ပြန်ဖွင့်ရင် အလိုအလျောက် ပြန်မှာရသည်။  

### Numbers on tickets · နံပါတ်များ (စာရင်းကိုက်)

| Paper / screen · စက္ကူ/မျက်နှာပြင် | What you see · မြင်ရမည် | Notes · မှတ်ချက် |
|-----------------------------------|-------------------------|------------------|
| Kitchen slip | `Order: #<id>` | Internal order id; printed at Submit |
| Kitchen / checkout item list | `Batch #1, #2…` | Submit rounds only — **not** the order id · kitchen တင်အုပ်စုသာ၊ Order # မဟုတ် |
| Cashier checkout header | Table/customer **+** `Order #<id>` | Same id as kitchen |
| Cashier receipt (invoice) | `Voucher: YYYYMMDD-NNNN` **and** `Order: #<id>` | Voucher at checkout (Myanmar date); Order # matches kitchen |
| Order History | Order # column + voucher; **Find Order # / voucher** box | Pick the day → type kitchen Order # (e.g. `42`) → open details |

**How to reconcile kitchen ↔ invoice · ကိုက်ကြည့်နည်း**

1. Read `Order: #…` from the kitchen paper.  
   Kitchen စက္ကူမှ `Order: #…` ယူပါ။  
2. On the paid receipt, the same `Order: #…` appears under the voucher line.  
   ငွေရှင်းဘောက်ချာတွင် voucher အောက်၌ **တူညီသော** `Order: #…` ပါသည်။  
3. Or open **Order History** → choose the date → type that number in **Find Order # / voucher** → see voucher + payment.  
   သို့မဟုတ် **Order History** → ရက်ရွေး → နံပါတ်ရိုက်ရှာ → voucher / ငွေပေးချေမှု ကြည့်ပါ။  

Voucher is assigned only at checkout (unpaid/cancelled never get one). Kitchen cannot show the voucher at print time.  
Voucher က ငွေရှင်းမှသာ ရသည် — kitchen ထွက်ချိန်တွင် voucher မရှိသေး။

---

## Where to log in / ဝင်ရောက်ရန် နေရာ

| Role | Page |
|------|------|
| root, admin | `/login` |
| cashier, waiter, account | `/pin-login` |
| Waiter UI | `/waiter` |
| Counter / admin / cashier | `/counter` |
| Order History | `/order-history` |

---

*Last aligned with POS behaviour including: waiter cancel restriction, cashier/admin cancel + stock qty, cancelled order history for admin, item sales reports, menu backup.*  
*နောက်ဆုံး ကိုက်ညီမှု: waiter cancel ကန့်သတ်၊ cashier/admin cancel နှင့် stock qty၊ admin cancelled history၊ item sales၊ menu backup။*

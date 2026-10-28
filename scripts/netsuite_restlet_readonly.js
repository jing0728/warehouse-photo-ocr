/**
 * @NApiVersion 2.1
 * @NScriptType Restlet
 * @NModuleScope SameAccount
 *
 * Warehouse photo-count read-only feed.
 *
 * This file is NOT run from this repository. It is uploaded into the NetSuite
 * File Cabinet and deployed as a RESTlet, so that the fields leaving NetSuite
 * are decided by this script rather than by whoever holds the token.
 *
 * The point of the design: NetSuite permissions are record-level, not
 * field-level. A role that may view a Sales Order can see its rate and amount,
 * and no permission checkbox turns that off. RESPONSE_FIELDS below is
 * therefore the actual guarantee -- every key in every response is built from
 * it, and assertNoFinancialFields() re-checks the finished payload before it
 * is returned. Anything not listed there cannot leave, even if the token leaks
 * and even if the role is later widened by mistake.
 *
 * Review checklist for whoever approves this script:
 *   1. RESPONSE_FIELDS contains no price, amount, cost, tax or billing field.
 *   2. Only `get` is exported -- there is no write path at all.
 *   3. FINANCIAL_PATTERN is the backstop; it throws rather than returning.
 */
define(["N/search", "N/error"], (search, error) => {
  "use strict";

  // ---------------------------------------------------------------------
  // The allowlist. This is the part to read and sign off on.
  // ---------------------------------------------------------------------
  const RESPONSE_FIELDS = {
    salesOrderHeader: ["soNumber", "poNumber", "status"],
    salesOrderLine: [
      "lineId", "item", "description", "quantity", "isClosed",
      "committed", "picked", "packed", "fulfilled", "backOrdered",
      "upc", "boxSize", "location",
      "length", "width", "height", "unitWeight",
    ],
    fulfillment: ["fulfillmentNumber", "item", "quantity"],
    itemMaster: [
      "item", "upc", "displayName", "description", "isInactive",
      "alternatePart", "boxSize", "length", "width", "height", "unitWeight",
    ],
  };

  // Backstop: if a future edit adds something priced, fail loudly instead of
  // quietly shipping it. Deliberately broad; no allowlisted key matches it.
  const FINANCIAL_PATTERN = /(rate|amount|price|cost|tax|margin|discount|billing|credit|currency|total)/i;

  // ---------------------------------------------------------------------
  // Account-specific field ids. LENGTH / WIDTH / HEIGHT / BOX SIZE are custom
  // item fields in most accounts, so their internal ids differ per account and
  // cannot be hard-coded here.
  //
  // To find each id: Customization > Lists, Records, & Fields > Item Fields,
  // open the field, and copy the value of "ID" (it looks like custitem_xxx).
  // Leaving an entry as "" omits that column from the response instead of
  // raising an error, so the feed still works before they are filled in.
  // ---------------------------------------------------------------------
  const CUSTOM_ITEM_FIELDS = {
    length: "",           // e.g. "custitem_item_length"
    width: "",            // e.g. "custitem_item_width"
    height: "",           // e.g. "custitem_item_height"
    boxSize: "",          // e.g. "custitem_box_size"
    alternatePart: "",    // e.g. "custitem_alternative_part"
    unitWeight: "weight", // standard item field; replace if the account uses a custom one
  };

  const asText = (value) => (value === null || value === undefined ? "" : String(value).trim());
  // Checkbox columns come back as boolean in 2.x but "T"/"F" in some contexts.
  const asBool = (value) => value === true || value === "T" || value === "true";
  const asNumber = (value) => {
    const parsed = parseFloat(String(value === null || value === undefined ? "" : value).replace(/,/g, ""));
    return isNaN(parsed) ? 0 : parsed;
  };

  /** Throw if any key anywhere in the finished payload looks financial. */
  function assertNoFinancialFields(payload, path) {
    if (Array.isArray(payload)) {
      payload.forEach((entry, index) => assertNoFinancialFields(entry, path + "[" + index + "]"));
      return;
    }
    if (payload === null || typeof payload !== "object") return;
    Object.keys(payload).forEach((key) => {
      if (FINANCIAL_PATTERN.test(key)) {
        throw error.create({
          name: "FINANCIAL_FIELD_BLOCKED",
          message: "refusing to return field " + path + "." + key,
          notifyOff: false,
        });
      }
      assertNoFinancialFields(payload[key], path + "." + key);
    });
  }

  /** Keep only the allowlisted keys, in the allowlisted order. */
  function project(row, allowed) {
    const output = {};
    allowed.forEach((key) => {
      if (Object.prototype.hasOwnProperty.call(row, key)) output[key] = row[key];
    });
    return output;
  }

  function itemColumn(fieldId) {
    return fieldId ? search.createColumn({ name: fieldId, join: "item" }) : null;
  }

  // ---------------------------------------------------------------------
  // Sales order: header + lines
  // ---------------------------------------------------------------------
  function readSalesOrder(soNumber) {
    const tranid = soNumber.replace(/^SO/i, "");
    const extraColumns = {
      length: itemColumn(CUSTOM_ITEM_FIELDS.length),
      width: itemColumn(CUSTOM_ITEM_FIELDS.width),
      height: itemColumn(CUSTOM_ITEM_FIELDS.height),
      boxSize: itemColumn(CUSTOM_ITEM_FIELDS.boxSize),
      unitWeight: itemColumn(CUSTOM_ITEM_FIELDS.unitWeight),
    };
    const columns = [
      search.createColumn({ name: "tranid" }),
      search.createColumn({ name: "otherrefnum" }),
      search.createColumn({ name: "statusref" }),
      search.createColumn({ name: "line" }),
      search.createColumn({ name: "item" }),
      search.createColumn({ name: "salesdescription", join: "item" }),
      search.createColumn({ name: "upccode", join: "item" }),
      search.createColumn({ name: "quantity" }),
      // Closed lines are returned but flagged, never silently dropped: the
      // audit snapshot must show what NetSuite showed, and the consumer
      // excludes isClosed lines from the expected count itself.
      search.createColumn({ name: "closed" }),
      search.createColumn({ name: "quantitycommitted" }),
      search.createColumn({ name: "quantitypicked" }),
      search.createColumn({ name: "quantitypacked" }),
      search.createColumn({ name: "quantityshiprecv" }),
      search.createColumn({ name: "quantitybackordered" }),
      search.createColumn({ name: "location" }),
    ];
    Object.keys(extraColumns).forEach((key) => {
      if (extraColumns[key]) columns.push(extraColumns[key]);
    });

    const results = [];
    search.create({
      type: search.Type.SALES_ORDER,
      filters: [
        ["numbertext", "is", "SO" + tranid], "AND",
        ["mainline", "is", "F"], "AND",
        ["taxline", "is", "F"], "AND",
        ["shipping", "is", "F"], "AND",
        ["cogs", "is", "F"],
      ],
      columns: columns,
    }).run().each((result) => {
      results.push(result);
      return results.length < 4000;
    });

    if (!results.length) {
      throw error.create({
        name: "SALES_ORDER_NOT_FOUND",
        message: "SO" + tranid + " not found",
        notifyOff: true,
      });
    }

    const first = results[0];
    const header = project({
      soNumber: asText(first.getValue({ name: "tranid" })),
      poNumber: asText(first.getValue({ name: "otherrefnum" })),
      status: asText(first.getText({ name: "statusref" })),
    }, RESPONSE_FIELDS.salesOrderHeader);

    const lines = results.map((result) => {
      const row = {
        lineId: asText(result.getValue({ name: "line" })),
        item: asText(result.getText({ name: "item" })),
        description: asText(result.getValue({ name: "salesdescription", join: "item" })),
        quantity: asNumber(result.getValue({ name: "quantity" })),
        isClosed: asBool(result.getValue({ name: "closed" })),
        committed: asNumber(result.getValue({ name: "quantitycommitted" })),
        picked: asNumber(result.getValue({ name: "quantitypicked" })),
        packed: asNumber(result.getValue({ name: "quantitypacked" })),
        fulfilled: asNumber(result.getValue({ name: "quantityshiprecv" })),
        backOrdered: asNumber(result.getValue({ name: "quantitybackordered" })),
        upc: asText(result.getValue({ name: "upccode", join: "item" })),
        location: asText(result.getText({ name: "location" })),
      };
      Object.keys(extraColumns).forEach((key) => {
        if (!extraColumns[key]) return;
        const raw = result.getValue(extraColumns[key]);
        row[key] = key === "boxSize" ? asText(raw) : asNumber(raw);
      });
      return project(row, RESPONSE_FIELDS.salesOrderLine);
    });

    return { header: header, lines: lines };
  }

  // ---------------------------------------------------------------------
  // Item fulfillments created from this sales order
  // ---------------------------------------------------------------------
  function readFulfillments(soNumber) {
    const tranid = soNumber.replace(/^SO/i, "");
    const byNumber = {};
    const order = [];
    search.create({
      type: search.Type.ITEM_FULFILLMENT,
      filters: [
        ["createdfrom.numbertext", "is", "SO" + tranid], "AND",
        ["mainline", "is", "F"], "AND",
        ["shipping", "is", "F"], "AND",
        ["taxline", "is", "F"],
      ],
      columns: [
        search.createColumn({ name: "tranid" }),
        search.createColumn({ name: "item" }),
        search.createColumn({ name: "quantity" }),
      ],
    }).run().each((result) => {
      const number = asText(result.getValue({ name: "tranid" }));
      if (!byNumber[number]) {
        byNumber[number] = [];
        order.push(number);
      }
      byNumber[number].push(project({
        fulfillmentNumber: number,
        item: asText(result.getText({ name: "item" })),
        // Fulfillment lines come back negative in search results.
        quantity: Math.abs(asNumber(result.getValue({ name: "quantity" }))),
      }, RESPONSE_FIELDS.fulfillment));
      return true;
    });
    return order.map((number) => ({ fulfillmentNumber: number, lines: byNumber[number] }));
  }

  // ---------------------------------------------------------------------
  // Item master: the daily sync that replaces the hand-exported skus.txt.
  // Deliberately carries no quantity of any kind -- the photo system never
  // needs stock levels, so the feed cannot leak them.
  // ---------------------------------------------------------------------
  function readItemMaster() {
    const columns = {
      item: search.createColumn({ name: "itemid" }),
      upc: search.createColumn({ name: "upccode" }),
      displayName: search.createColumn({ name: "displayname" }),
      description: search.createColumn({ name: "salesdescription" }),
      isInactive: search.createColumn({ name: "isinactive" }),
    };
    Object.keys(CUSTOM_ITEM_FIELDS).forEach((key) => {
      const fieldId = CUSTOM_ITEM_FIELDS[key];
      if (fieldId) columns[key] = search.createColumn({ name: fieldId });
    });

    const rows = [];
    const paged = search.create({
      type: search.Type.ITEM,
      // Inventory items only -- service/kit/assembly records would pollute
      // the OCR unique-match pool. Inactive items stay in: a label bearing a
      // retired part number must resolve and alarm, not silently miss.
      filters: [["type", "anyof", "InvtPart"]],
      columns: Object.keys(columns).map((key) => columns[key]),
    }).runPaged({ pageSize: 1000 });

    paged.pageRanges.forEach((pageRange) => {
      paged.fetch({ index: pageRange.index }).data.forEach((result) => {
        const row = {
          item: asText(result.getValue(columns.item)),
          upc: asText(result.getValue(columns.upc)),
          displayName: asText(result.getValue(columns.displayName)),
          description: asText(result.getValue(columns.description)),
          isInactive: asBool(result.getValue(columns.isInactive)),
        };
        Object.keys(CUSTOM_ITEM_FIELDS).forEach((key) => {
          if (!columns[key]) return;
          const raw = result.getValue(columns[key]);
          row[key] = key === "boxSize" || key === "alternatePart" ? asText(raw) : asNumber(raw);
        });
        rows.push(project(row, RESPONSE_FIELDS.itemMaster));
      });
    });
    return rows;
  }

  // ---------------------------------------------------------------------
  // Entry point. Read-only by construction: no post/put/delete is exported,
  // so the deployment physically cannot accept a write.
  // ---------------------------------------------------------------------
  function get(requestParams) {
    const params = requestParams || {};
    const resource = asText(params.resource) || "salesorder";
    let payload;

    if (resource === "salesorder") {
      const soNumber = asText(params.so);
      if (!/^(SO)?\d+$/i.test(soNumber)) {
        throw error.create({
          name: "INVALID_SO",
          message: "so must be a sales order number",
          notifyOff: true,
        });
      }
      const order = readSalesOrder(soNumber);
      payload = {
        resource: resource,
        salesOrder: order.header,
        lines: order.lines,
        fulfillments: readFulfillments(soNumber),
      };
    } else if (resource === "itemmaster") {
      payload = {
        resource: resource,
        items: readItemMaster(),
      };
    } else {
      throw error.create({
        name: "UNKNOWN_RESOURCE",
        message: "resource must be salesorder or itemmaster",
        notifyOff: true,
      });
    }

    assertNoFinancialFields(payload, "response");
    return payload;
  }

  return { get: get };
});

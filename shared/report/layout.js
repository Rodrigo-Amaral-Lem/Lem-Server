// SPDX-License-Identifier: GPL-3.0-only
// The single PDF layout used by native Qt and the server's isolated Qt worker.
// Coordinates and font sizes are points; all fonts/artwork ship with this file.
function renderReport(report, styles, host) {
    "use strict";
    var snapshot = report.snapshot || {}, charger = snapshot.charger || {}, contract = snapshot.contract || {};
    var payload = report.payload || {}, answers = payload.answers || {};
    // Historical signatures retain their old question keys when the evidence moves
    // to ANT checkpoints. The photo ID still identifies the signed image.
    var historicalSignatures = Object.create(null);
    Object.keys(payload.legacy_signatures || {}).forEach(function(key) {
        var entry = payload.legacy_signatures[key];
        if (entry && entry.photo_id) historicalSignatures[entry.photo_id] = entry;
    });
    var job = snapshot.intervention || {};
    var title = job.kind === "commissioning" ? "RELATÓRIO DE COMISSIONAMENTO" :
                job.kind === "corrective" ? "RELATÓRIO DE MANUTENÇÃO CORRETIVA" : "RELATÓRIO DE MANUTENÇÃO";
    var presentation = report.presentation || {issuer: "Lem", client_logos: contract.report_logos || []};
    var style = styles[presentation.issuer] || styles.Lem;
    var left = 35, width = 525, bottom = 790, y = 35, page = 1;
    var ink = "#263238", muted = "#52616a";
    function str(value) {
        if (value === undefined || value === null) return "";
        if (typeof value === "boolean") return value ? "Sim" : "Não";
        return typeof value === "object" ? JSON.stringify(value) : String(value);
    }
    // Render the current connector name in frozen snapshots/templates too.
    // Answers, observations, item IDs and original evidence remain untouched.
    function connectorText(value) {
        return str(value).replace(/\bMennekes\s+(?:Type|Tipo)\s*2\b/gi, "AC Type 2");
    }
    function footer() {
        host.rect(left, 803, width, 1, style.accent);
        host.text(style.label + (job.kind === "commissioning" ? " · Comissionamento PCVE" : " · Relatório de manutenção PCVE"), left, 813, 8, false, muted);
        host.text("Página " + page, 510, 813, 8, false, muted);
    }
    function next() {
        footer(); host.page(); page++; y = 35;
        host.text(style.label + " · " + str(charger.external_id), left, y, 9, true, style.primary);
        host.rect(left, y + 18, width, 1, style.accent); y += 32;
    }
    function room(height) { if (y + height > bottom) next(); }
    function text(value, size, bold, color) {
        size = size || 9;
        var lines = host.wrap(str(value), width, size, !!bold);
        for (var i = 0; i < lines.length; i++) {
            room(size + 5); host.text(lines[i], left, y, size, !!bold, color || ink); y += size + 5;
        }
        y += 3;
    }
    function heading(value, followingHeight) {
        var lines = host.wrap(str(value), width - 20, 11, true);
        // Keep the entire section heading with the beginning of its first item.
        room(8 + lines.length * 23 + 12 + followingHeight);
        y += 8;
        for (var i = 0; i < lines.length; i++) {
            room(23); host.rect(left, y, width, 23, style.primary);
            host.text(lines[i], left + 10, y + 4, 11, true, "#ffffff"); y += 23;
        }
        host.rect(left, y, width, 2, style.accent); y += 12;
    }
    var additionalDetails = [];
    var onCover = true;
    function row(label, value) {
        if (!str(value).trim()) return;
        var labels = host.wrap(label, 116, 9, true), lines = host.wrap(str(value), width - 145, 9, false);
        var n = Math.max(labels.length, lines.length);
        // Keep the first question on page two even for long, imported station details.
        // Move whole fields to the appendix so their labels and values stay together.
        if (onCover && y + n * 22 > bottom - 20) {
            additionalDetails.push([label, value]);
            return;
        }
        for (var i = 0; i < n; i++) {
            room(22); host.rect(left, y, 135, 22, style.pale);
            host.text(labels[i] || "", left + 7, y + 4, 9, true, ink);
            host.text(lines[i] || "", left + 142, y + 4, 9, false, ink);
            host.rect(left, y + 21.5, width, 0.5, "#dbe3e7"); y += 22;
        }
    }
    function image(source, x, top, w, h) { host.image(source, x, top, w, h); }
    var photoGap = 15, photoColumn = (width - photoGap) / 2;
    function drawEvidenceRow(first, second) {
        var entries = second ? [first, second] : [first];
        var height = 0;
        entries.forEach(function(entry) {
            var maxWidth = entry.signed ? 240 : second ? photoColumn : 380;
            var maxHeight = entry.signed ? 110 : 280;
            var scale = Math.min(maxWidth / entry.size[0], maxHeight / entry.size[1]);
            entry.w = entry.size[0] * scale;
            entry.h = entry.size[1] * scale;
            height = Math.max(height, entry.h);
        });
        if (!second) {
            // Signatures and long captions keep the full text width.
            room(height + 40);
            image(first.path, left, y, first.w, first.h);
            y += height + 5;
            text(first.caption, 8, false, muted);
            return;
        }

        // Reserve both images and their captions together, even across a page break.
        var captionHeight = 5 + 13 + 3; // Gap, one 8 pt line and trailing space, as in text().
        room(height + captionHeight);
        entries.forEach(function(entry, index) {
            var start = left + index * (photoColumn + photoGap);
            var inset = (photoColumn - entry.w) / 2;
            var captionFits = host.wrap(entry.caption, photoColumn - inset, 8, false).length === 1;
            image(entry.path, start + inset, y, entry.w, entry.h);
            host.text(entry.caption, captionFits ? start + inset : start, y + entry.h + 5, 8, false, muted);
        });
        y += height + captionHeight;
    }
    image("data:" + style.png, left, 35, 165, 66);
    var logos = (presentation.client_logos || []).filter(function(logo) { return logo.id !== "Lem" && logo.id !== "CSMTEC"; }).slice(0, 2);
    for (var l = 0; l < logos.length; l++) image("data:" + logos[l].png, left + width - logos.length * 150 + l * 150, 35, 140, 66);
    y = 118;
    text(title, 17, true, style.primary);
    host.rect(left, y + 1, width, 3, style.accent); y += 18;
    row("Entidade", style.label);
    row("Intervenção", job.reference);
    row("Contrato", contract.name); row("Cliente", contract.company); row("ID do carregador", charger.external_id);
    var fields = [["address", "Morada"], ["postal_code", "Código postal"], ["cpe", "CPE"], ["manufacturer", "Fabricante"],
        ["model", "Modelo"], ["serial", "Número de série"], ["power", "Potência"], ["power_limit", "Limitação de potência"],
        ["connectors", "Tomadas / fichas"], ["latitude", "Latitude"], ["longitude", "Longitude"], ["region", "CCDR"], ["energy_supply", "Fornecimento de energia"]];
    fields.forEach(function(field) {
        var value = str(charger[field[0]]).trim();
        if (field[0] === "connectors") value = connectorText(value);
        // Historical reports may include a legacy unit in the number itself.
        if (field[0] === "power" || field[0] === "power_limit") value = value.replace(/(\d)(?:\s*k(?:w|va))+$/i, "$1");
        if (value && (field[0] === "power" || field[0] === "power_limit")) value += " kVA";
        row(field[1], value);
    });
    row("Report / Revisão", report.identifier + " / " + str(report.revision || 0));
    row("Estado", report.status === "closed" ? "FECHADO" : "RASCUNHO");
    row("Técnico", report.technician || (answers["FIN.02"] || {}).value);
    row("Início", host.date(payload.started || report.started || ""));
    row("Fim", host.date(payload.finished || report.finished || ""));
    row("Report de origem", payload.source_report_id);
    onCover = false;
    if (additionalDetails.length) text("Dados de identificação adicionais no fim do relatório.", 9, false, muted);
    var sections = (report.template.sections || []).filter(function(section) { return (section.items || []).length; });
    if (sections.length) next();
    var questionStartHeight = 52;
    // A copy group can move, split or share a section with another group.
    // Only older forms without group metadata depend on the section ID.
    function hasGroup(section, group) {
        return section.id !== "ANT" && section.items.some(function(item) { return item.copy_group === group; });
    }
    var origins = [];
    function addOrigin(group, origin, prefix) {
        if (!origin) return;
        var explicit = sections.some(function(section) { return hasGroup(section, group); });
        origins.push({
            group: group, explicit: explicit,
            caption: prefix + str(origin.source_station_id) + " · " + host.date(origin.copied_at || "")
        });
    }
    addOrigin("MAN", payload.measurement_copy, "Medições copiadas de ");
    addOrigin("QVE", payload.qve_copy, "QVE copiado de ");
    sections.forEach(function(section) {
        var originText = origins.filter(function(origin) {
            return origin.explicit ? hasGroup(section, origin.group) : section.id === origin.group;
        }).map(function(origin) { return origin.caption; }).join("\n");
        var originHeight = originText ? host.wrap(originText, width, 9, false).length * 14 + 3 : 0;
        heading(section.title, originHeight + questionStartHeight);
        if (originText) text(originText);
        (section.items || []).forEach(function(item) {
            var id = item.id, answer = answers[id] || {}, raw = str(answer.value), label = connectorText(item.label);
            // The saved display code can change independently of answers and media.
            var code = item.display_code || id;
            var notes = str(answer.notes);
            // Present the new spelling in older reports while retaining custom
            // observations and the stored historical answers as entered.
            var historicalRow = section.id === "ANT";
            if (historicalRow) label = str(item.label);
            if (!historicalRow && id === "EST.15") {
                label = label.replace("(POS)", "(TPM)");
                if (notes === "Sem POS" && answer.suggested_notes === notes) notes = "Sem TPM";
            }
            if (!historicalRow && /^(MAN\.0[4-6]|PC02\.0[5-7])$/.test(id)) label = label.replace("380-420 V", "360-440 V");
            if (!historicalRow && /^(MAN\.0[7-9]|PC02\.(08|09|10))$/.test(id)) label = label.replace("200-250 V", "207-253 V");
            room(questionStartHeight); text(code + " · " + label, 10, true);
            if (historicalRow) {
                var source = [item.original_code, item.original_section,
                              item.archive_version ? "Checklist v" + item.archive_version : ""];
                if (source.some(Boolean)) text(source.filter(Boolean).join(" · "));
                // Preserve a frozen implicit time even when the answer field was absent.
                var historicalValue = item.instantaneous_default && Measurements.instantaneous(raw) ? "Instantâneo" : raw;
                if (historicalValue || !notes) text("Resposta: " + (historicalValue || "Sem resposta"));
                if (item.measurement_unit) text("Unidade: " + item.measurement_unit);
                if (item.help && item.original_item) text(item.help);
            } else if (item.kind === "notes") {
                if (raw.trim()) text(raw);
                else if (!notes.trim()) text("Sem observações");
            } else {
                // Old frozen current readings may be unitless; never relabel them as mA.
                var measurementId = Number(report.template.version) < 7 && /^(MAN\.11|MAN\.12)$/.test(id) ? "legacy-" + id : item.measurement_key || id;
                var formatted = Measurements.format(measurementId, raw), nok = Measurements.outside(measurementId, raw);
                if (item.instantaneous_default && Measurements.instantaneous(raw)) formatted = "Instantâneo";
                text("Resposta: " + ((formatted === null ? raw : formatted) || "Por preencher") + (nok ? " · NOK — fora dos limites" : ""), 9, nok, nok ? "#a12626" : ink);
            }
            if (answer.assessment) text("Avaliação: " + answer.assessment);
            if (notes.trim()) text("Observações: " + notes);
            var signature = (payload.signatures || {})[id];
            var signaturePrefix = historicalRow ? "Assinatura histórica de " : "Assinatura de ";
            var signatureCaption = signature ? signaturePrefix + str(signature.signed_by) + " · " + host.date(signature.signed_at || "") : "";
            // Only consecutive photos of this question share a row. A video,
            // signature or unreadable file ends the row without reordering it.
            var pendingPhoto = null;
            function flushPhoto() {
                if (pendingPhoto) drawEvidenceRow(pendingPhoto);
                pendingPhoto = null;
            }
            (report.photos || []).filter(function(photo) { return photo.checkpoint === id; }).forEach(function(photo) {
                if (str(photo.mime).indexOf("video/") === 0) {
                    flushPhoto();
                    text("Evidência " + code + " · Vídeo (ficheiro incluído na exportação ZIP)");
                    return;
                }
                var isSignature = signature && signature.photo_id === photo.id;
                var historical = historicalSignatures[photo.id];
                var caption = "Evidência " + code;
                if (isSignature) {
                    caption = signatureCaption;
                    signatureCaption = "";
                } else if (historical) {
                    caption = "Assinatura histórica";
                    if (historical.signed_by) caption += " de " + str(historical.signed_by);
                    if (historical.signed_at) caption += " · " + host.date(historical.signed_at);
                }
                var size = host.imageSize(photo.path);
                if (size.length !== 2 || !size[0] || !size[1]) {
                    flushPhoto();
                    text(caption + " · imagem ilegível; não foi possível incluí-la no PDF");
                    return;
                }
                var entry = {path: photo.path, size: size, caption: caption, signed: isSignature || historical};
                if (entry.signed || host.wrap(caption, photoColumn, 8, false).length !== 1) {
                    flushPhoto();
                    drawEvidenceRow(entry);
                } else if (pendingPhoto) {
                    drawEvidenceRow(pendingPhoto, entry);
                    pendingPhoto = null;
                } else {
                    pendingPhoto = entry;
                }
            });
            flushPhoto();
            // Older reports may retain the signer even when there is no matching image.
            if (signatureCaption) text(signatureCaption, 9);
            y += 8;
        });
    });
    if (additionalDetails.length) {
        next();
        heading("Dados de identificação adicionais", 22);
        additionalDetails.forEach(function(detail) { row(detail[0], detail[1]); });
    }
    footer();
}

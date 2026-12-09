function handleAlmaCalendarRequest_(action, data, identity) {
  if (action === "calendarList") {
    return { success: true, events: listAlmaCalendarEvents_(data.month) };
  }
  if (action === "calendarUpsert") {
    const event = upsertAlmaCalendarEvent_(data.event);
    logAlmaManagementAction_(identity, action, "calendar", event.id);
    return { success: true, event: event };
  }
  if (action === "calendarDelete") {
    deleteAlmaCalendarEvent_(data.id);
    logAlmaManagementAction_(identity, action, "calendar", String(data.id || ""));
    return { success: true };
  }
  throw new Error("Acción de calendario no válida.");
}

function getAlmaSharedCalendar_() {
  const properties = PropertiesService.getScriptProperties();
  const calendarId = String(properties.getProperty("ALMA_GOOGLE_CALENDAR_ID") || "").trim();
  if (!calendarId) {
    throw new Error("Configura ALMA_GOOGLE_CALENDAR_ID en las propiedades del Apps Script.");
  }
  const calendar = CalendarApp.getCalendarById(calendarId);
  if (!calendar) {
    throw new Error("No se encontró el calendario compartido o la cuenta propietaria de Apps Script no tiene acceso.");
  }
  return {
    calendar: calendar,
    timeZone: String(properties.getProperty("ALMA_CALENDAR_TIME_ZONE") || "America/Guayaquil").trim(),
  };
}

function authorizeAlmaCalendarAccess() {
  return getAlmaSharedCalendar_().calendar.getName();
}

function normalizeAlmaCalendarEvent_(input, timeZone) {
  if (!input || typeof input !== "object" || Array.isArray(input)) {
    throw new Error("Los datos de la cita no son válidos.");
  }
  const title = String(input.title || "").trim();
  const client = String(input.client || "").trim();
  const location = String(input.location || "").trim();
  const description = String(input.description || "").trim();
  const date = String(input.date || "").trim();
  const startTime = String(input.startTime || "").trim();
  const endTime = String(input.endTime || "").trim();
  const id = String(input.id || "").trim();
  if (!title || title.length > 200) throw new Error("El título de la cita es obligatorio y admite hasta 200 caracteres.");
  if (client.length > 180 || location.length > 500 || description.length > 5000) {
    throw new Error("La cita supera el tamaño permitido.");
  }
  if (!isValidAlmaManagementDate_(date)) throw new Error("La fecha de la cita no es válida.");
  if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(startTime) || !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(endTime)) {
    throw new Error("Las horas de la cita no son válidas.");
  }
  if (id.length > 200) throw new Error("El identificador de la cita no es válido.");
  const start = Utilities.parseDate(date + " " + startTime, timeZone, "yyyy-MM-dd HH:mm");
  const end = Utilities.parseDate(date + " " + endTime, timeZone, "yyyy-MM-dd HH:mm");
  if (end.getTime() <= start.getTime()) throw new Error("La hora de fin debe ser posterior a la hora de inicio.");
  return {
    id: id,
    title: title,
    client: client,
    location: location,
    description: description.replace(/\[\[ALMA_EVENT_META\]\]/g, ""),
    date: date,
    startTime: startTime,
    endTime: endTime,
    start: start,
    end: end,
  };
}

function encodeAlmaCalendarDescription_(description, client) {
  const metadata = JSON.stringify({ client: client });
  return description + (description ? "\n\n" : "") + "[[ALMA_EVENT_META]]" + metadata;
}

function decodeAlmaCalendarDescription_(description) {
  const marker = "[[ALMA_EVENT_META]]";
  const markerIndex = description.lastIndexOf(marker);
  if (markerIndex < 0) return { description: description, client: "", managed: false };
  const text = description.slice(0, markerIndex).replace(/\s+$/, "");
  try {
    const metadata = JSON.parse(description.slice(markerIndex + marker.length));
    return { description: text, client: String(metadata.client || ""), managed: true };
  } catch (error) {
    return { description: description, client: "", managed: false };
  }
}

function listAlmaCalendarEvents_(monthValue) {
  const month = String(monthValue || "");
  if (!/^\d{4}-(?:0[1-9]|1[0-2])$/.test(month)) throw new Error("El mes solicitado no es válido.");
  const settings = getAlmaSharedCalendar_();
  const parts = month.split("-").map(Number);
  const year = parts[0];
  const monthNumber = parts[1];
  const nextMonth = monthNumber === 12
    ? (year + 1) + "-01"
    : year + "-" + String(monthNumber + 1).padStart(2, "0");
  const start = Utilities.parseDate(month + "-01 00:00", settings.timeZone, "yyyy-MM-dd HH:mm");
  const end = Utilities.parseDate(nextMonth + "-01 00:00", settings.timeZone, "yyyy-MM-dd HH:mm");
  return settings.calendar.getEvents(start, end).map(function (event) {
    const eventStart = event.getStartTime();
    const eventEnd = event.getEndTime();
    const details = decodeAlmaCalendarDescription_(event.getDescription() || "");
    return {
      id: event.getId(),
      title: event.getTitle(),
      client: details.client,
      location: event.getLocation() || "",
      description: details.description,
      managed: details.managed,
      date: Utilities.formatDate(eventStart, settings.timeZone, "yyyy-MM-dd"),
      startTime: Utilities.formatDate(eventStart, settings.timeZone, "HH:mm"),
      endTime: Utilities.formatDate(eventEnd, settings.timeZone, "HH:mm"),
      allDay: event.isAllDayEvent(),
    };
  }).sort(function (left, right) {
    return (left.date + left.startTime).localeCompare(right.date + right.startTime);
  });
}

function upsertAlmaCalendarEvent_(input) {
  const settings = getAlmaSharedCalendar_();
  const normalized = normalizeAlmaCalendarEvent_(input, settings.timeZone);
  const description = encodeAlmaCalendarDescription_(normalized.description, normalized.client);
  let event;
  if (normalized.id) {
    event = settings.calendar.getEventById(normalized.id);
    if (!event) throw new Error("La cita ya no existe en el calendario compartido.");
    event.setTitle(normalized.title);
    event.setTime(normalized.start, normalized.end);
    event.setLocation(normalized.location);
    event.setDescription(description);
  } else {
    event = settings.calendar.createEvent(normalized.title, normalized.start, normalized.end, {
      location: normalized.location,
      description: description,
    });
  }
  return {
    id: event.getId(),
    title: event.getTitle(),
    date: normalized.date,
    startTime: normalized.startTime,
    endTime: normalized.endTime,
  };
}

function deleteAlmaCalendarEvent_(eventId) {
  const id = String(eventId || "").trim();
  if (!id || id.length > 200) throw new Error("El identificador de la cita no es válido.");
  const settings = getAlmaSharedCalendar_();
  const event = settings.calendar.getEventById(id);
  if (!event) throw new Error("La cita ya no existe en el calendario compartido.");
  event.deleteEvent();
}

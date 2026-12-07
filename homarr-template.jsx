<Stack gap="sm" p="xs" h="100%">
  <Group justify="space-between" align="center">
    <Group gap="xs">
      <ThemeIcon color="blue" variant="light" size="lg"><Icon name="calendar-week" size={20} /></ThemeIcon>
      <Text fw={800} size="lg">Syncro Weekly Schedule</Text>
    </Group>
    <Group gap="xs">
      <Badge color="blue" variant="light">Mon – Fri</Badge>
      <RefreshButton />
    </Group>
  </Group>
  <Group align="center" gap="md">
    <Select
      bind="selectedWeek"
      label="Week"
      defaultValue="current"
      w={220}
      data={[
        { value: "minus2", label: "Two weeks ago" },
        { value: "minus1", label: "Last week" },
        { value: "current", label: "This week" },
        { value: "plus1", label: "Next week" },
        { value: "plus2", label: "Two weeks ahead" }
      ]}
    />
    <Text size="xs" c="dimmed">Eastern Time</Text>
  </Group>
  {status.weekly?.ok === false
    ? <Alert color="red" title="Calendar unavailable">Check the bridge logs and the Homarr source authentication.</Alert>
    : null}
  {status.weekly?.loading && !data.weekly
    ? <Text c="dimmed">Loading calendar…</Text>
    : null}
  {data.weekly?.weeks
    ? data.weekly.weeks
        .filter(w => w.key === (inputs.selectedWeek ?? "current"))
        .map(w =>
          <Stack key={w.key} gap="sm" style={{ flex: 1, minHeight: 0 }}>
            <Group justify="space-between">
              <Text fw={800} size="md" c="#60A5FA">{w.label}</Text>
              <Badge color="cyan" variant="light">{w.count} appointments</Badge>
            </Group>
            <ScrollArea h="100%" type="auto" offsetScrollbars>
              <SimpleGrid cols={5} spacing="xs">
                {w.days.map(day =>
                  <Stack key={day.date} gap="xs">
                    <Group justify="space-between" gap="xs" bg="#202938" p="xs" style={{ borderRadius: 6 }}>
                      <Text fw={800} size="sm" c="#34D399">{day.label}</Text>
                      <Badge color="gray" variant="light" size="xs">{day.count}</Badge>
                    </Group>
                    {day.events.length === 0
                      ? <Text size="xs" c="dimmed" ta="center">No appointments</Text>
                      : day.events.map(e =>
                        <Paper key={e.id + day.date} withBorder p="xs" radius="sm" bg={e.allDay ? "#293548" : "#252b36"}>
                          <Stack gap={3}>
                            <Text fw={700} size="xs" c="#60A5FA">{e.time}</Text>
                            {e.url
                              ? <Anchor href={e.url} target="_blank" rel="noopener noreferrer" fw={700} size="sm">{e.title}</Anchor>
                              : <Text fw={700} size="sm">{e.title}</Text>}
                            {e.location
                              ? <Text size="xs" c="dimmed">{e.location}</Text>
                              : null}
                          </Stack>
                        </Paper>
                      )}
                  </Stack>
                )}
              </SimpleGrid>
            </ScrollArea>
          </Stack>
        )
    : null}
</Stack>

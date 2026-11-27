import ConferenceDetails from "@/components/conferences/ConferenceDetails";

export default async function ConferencePage({
  params,
  searchParams,
}: PageProps<"/conferences/[id]">) {
  const [{ id }, query] = await Promise.all([params, searchParams]);
  const returnTo = Array.isArray(query.returnTo) ? query.returnTo[0] : query.returnTo;
  return <ConferenceDetails id={id} returnTo={returnTo} />;
}

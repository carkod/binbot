import { readApiResponse } from "../utils/api";
import type { StandardResponse } from "../utils/api.types";
import type { BotStatus } from "../utils/enums";
import type { AutotradeSettings } from "./autotradeApiSlice";
import type { Bot } from "./bots/botInitialState";
import { userApiSlice, userMutationQuery } from "./userApiSlice";

const PAPER_BOTS_URL = "/paper-trading";

const PAPER_SETTINGS_URL = "/autotrade-settings/paper-trading";

export const paperTradingApiSlice = userApiSlice.injectEndpoints({
  endpoints: (build) => ({
    getPaperBots: build.query<Bot[], BotStatus>({
      query: (status) => ({ url: PAPER_BOTS_URL, params: { status } }),
      providesTags: ["paper-bots"],
      transformResponse: (response: StandardResponse<Bot[]>) =>
        readApiResponse(response),
    }),
    getPaperBot: build.query<Bot | null, string>({
      query: (id) => ({ url: `${PAPER_BOTS_URL}/${id}` }),
      providesTags: ["paper-bots"],
      transformResponse: (response: StandardResponse<Bot | null>) =>
        readApiResponse(response),
    }),
    deactivatePaperBot: build.mutation<Bot, string>({
      queryFn: (id, api, extraOptions) =>
        userMutationQuery<Bot>(
          { url: `${PAPER_BOTS_URL}/deactivate/${id}`, method: "POST" },
          api,
          extraOptions,
          "Closing paper bot failed",
        ),
      invalidatesTags: ["paper-bots"],
    }),
    getPaperSettings: build.query<AutotradeSettings, void>({
      query: () => ({ url: PAPER_SETTINGS_URL }),
      providesTags: ["paper-settings"],
      transformResponse: (response: StandardResponse<AutotradeSettings>) =>
        readApiResponse(response),
    }),
    editPaperSettings: build.mutation<void, AutotradeSettings>({
      queryFn: (body, api, extraOptions) =>
        userMutationQuery<void>(
          { url: PAPER_SETTINGS_URL, method: "PUT", body },
          api,
          extraOptions,
          "Saving paper settings failed",
        ),
      invalidatesTags: ["paper-settings"],
    }),
  }),
});

export const {
  useGetPaperBotsQuery,
  useGetPaperBotQuery,
  useDeactivatePaperBotMutation,
  useGetPaperSettingsQuery,
  useEditPaperSettingsMutation,
} = paperTradingApiSlice;
